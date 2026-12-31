"""
loadout.py — one answer to "what are this player's actual stats?"

The problem this fixes
----------------------
A player's effective stats came from three sources — the blade, equipped parts,
and their avatar — and every consumer assembled them differently:

  * PvP battle      applied parts, applied avatar
  * boss battle     applied NEITHER
  * profile card    applied neither (avatar bonuses were computed on the
                    fallback embed path only, which runs when the card render
                    FAILS, so the card players actually see showed base stats)
  * info card       applied neither

So equipping parts or an avatar visibly changed nothing outside PvP, and did
nothing at all in a boss fight. Anyone testing it would conclude the equip
didn't work.

Fixing that in four places would leave four copies to drift apart again, so
resolution lives here and every consumer calls `effective_blade()`.

What it does NOT do
-------------------
Only the flat/percent STAT bonuses are folded into the returned blade. An
avatar's timing-based signature skills (dodge, counter, nth-hit, resistance)
stay with `AvatarBonuses` and are applied by the battle engine at the moment
they trigger — flattening those into a stat would silently change what they
mean. `effective_blade()` returns the bonuses object alongside the blade so a
caller that can honour them still can.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Optional

log = logging.getLogger("beyblade_bot.loadout")

# Stat keys as they appear in a blade dict, mapped to the AvatarBonuses field
# pair that modifies them.
_AVATAR_STAT_MAP = {
    "attack":  ("attack_flat", "attack_percent"),
    "defense": ("defence_flat", "defence_percent"),
    "stamina": ("stamina_flat", "stamina_percent"),
    "special": ("special_move_flat", "special_move_percent"),
}


def part_bonuses(profile: dict, blade: Optional[dict] = None) -> dict[str, int]:
    """Net stat DELTAS from the player's EQUIPPED parts.

    Reads `equipped_parts` (the active loadout), not `parts` (everything they
    own) — owning a part has never been meant to grant its bonus.

    Delegates to `shop.get_part_stat_deltas` rather than walking the catalogue
    itself. This function used to do its own walk and read only `part["bonus"]`,
    silently dropping the `penalty_stat` / `penalty` fields that 33 of the 50
    parts carry. That made a Hyper Driver read as "+35 attack" here and
    "+35 attack, −30 defence" in the profile card and the battle engine, so the
    same loadout produced three different stat lines depending on which screen
    you were looking at — and a player who equipped a matched pair could see a
    stat that did not move at all and conclude the part did nothing.
    """
    from utils.character_registry import REGISTRY
    if blade and "main_frame" in blade and isinstance(profile.get("inventory"), list):
        from utils.bey_components import assemble
        _assembled, delta = assemble(profile, blade)
        # Keep existing Ring accessories as modifiers to the frame.
        from cogs.economy.shop import get_part_stat_deltas
        rings = [name for name in profile.get("equipped_parts") or [] if not REGISTRY.part(name)]
        for stat, value in get_part_stat_deltas(rings).items():
            delta[stat] = delta.get(stat, 0) + value
        return delta
    equipped = profile.get("equipped_parts") or []
    if not equipped:
        return {}
    try:
        from cogs.economy.shop import get_part_stat_deltas
    except Exception as e:                           # noqa: BLE001
        log.debug("parts catalog unavailable: %s", e)
        return {}
    return get_part_stat_deltas(list(equipped))


def bey_level_and_stats(profile: dict, blade: dict) -> tuple[int, dict]:
    """(level, stats at that level) for one owned bey.

    Returns the blade's PRINTED stats at level 1, so an unlevelled bey is
    byte-identical to what it was before levels existed.

    Extracted so the battle engine can level a blade without re-deriving "which
    level is this bey" — two copies of that lookup is how PvP ended up applying
    a flat trainer multiplier while every other mode used the per-type growth
    curve. Never raises: an unreadable profile degrades to level 1.
    """
    from utils import bey_levels as BL
    # Reloading a cog does not reload its shared utils. A live upload can
    # therefore pair this new loadout with the pre-HP-balance module.
    if not callable(getattr(BL, "level_base_stats", None)):
        import importlib
        BL = importlib.reload(BL)
        if not callable(getattr(BL, "level_base_stats", None)):
            raise RuntimeError("Update utils/bey_levels.py and restart the bot; "
                               "the deployed leveling module is outdated.")
    printed = BL.level_base_stats(blade)
    try:
        name = blade.get("name")
        if not name:
            return 1, printed
        entry = (profile.get("bey_progress") or {}).get(str(name))
        if not entry and blade.get("base_name"):
            entry = (profile.get("bey_progress") or {}).get(str(blade.get("base_name")))
        if not entry:
            return 1, printed
        level = BL.level_from_xp(entry.get("xp", 0))
        if level <= 1:
            return 1, printed
        return level, BL.stats_at(blade, level, entry.get("ivs"))
    except Exception as e:                           # noqa: BLE001
        log.debug("bey level lookup failed: %s", e)
        return 1, printed


async def avatar_bonuses(user_id: int, profile=None):
    """The player's avatar bonuses, or the null set if anything goes wrong.

    Never raises: a broken avatar must not stop a card rendering or a fight
    starting.
    """
    try:
        from cogs.avatar import avatar_engine, NULL_BONUSES
        return await avatar_engine.get_battle_bonuses(user_id, profile=profile) or NULL_BONUSES
    except Exception as e:                           # noqa: BLE001
        log.debug("avatar bonuses unavailable for %s: %s", user_id, e)
        try:
            from cogs.avatar import NULL_BONUSES
            return NULL_BONUSES
        except Exception:                            # noqa: BLE001
            return None


def mastery_multiplier(profile: Optional[dict], blade_name: Optional[str]) -> float:
    """Combat stat multiplier from Blade Mastery on an already-loaded profile."""
    if not blade_name or not isinstance(profile, dict):
        return 1.0
    try:
        from cogs.extras.mastery import MASTERY_BONUS_PER_LEVEL, level_from_xp
        entry = (profile.get("mastery") or {}).get(blade_name) or {}
        return 1.0 + level_from_xp(entry.get("xp", 0)) * MASTERY_BONUS_PER_LEVEL
    except Exception:                                    # noqa: BLE001
        return 1.0


def assemble_blade_stats(
    profile: dict,
    blade: dict,
    *,
    include_parts: bool = True,
    av=None,
) -> tuple[dict, dict[str, dict], int, dict[str, float], dict[str, int]]:
    """Shared sync level + part + optional avatar stat assembly for cards and sessions."""
    from copy import deepcopy
    from utils.spin_mode import resolve as _resolve_spin

    resolved = _resolve_spin(profile, blade)
    raw_base = dict(resolved.get("stats") or {})
    base = dict(raw_base)
    level = int(resolved.get("level", 1) or 1)
    if include_parts:
        level, base = bey_level_and_stats(profile, resolved)

    assembled = None
    if include_parts and "main_frame" in resolved and isinstance(profile.get("inventory"), list):
        from utils.bey_components import assemble
        assembled, parts = assemble(profile, resolved)
        for stat, value in assembled["component_snapshot"]["legacy_frame_modifiers"].items():
            parts[stat] = parts.get(stat, 0) + value
    else:
        parts = part_bonuses(profile, resolved) if include_parts else {}
    stats: dict[str, float] = {}
    breakdown: dict[str, dict] = {}
    methods = {"attack": "apply_attack_bonus", "defense": "apply_defence_bonus",
               "stamina": "apply_stamina_bonus"}
    for stat in set(base) | set(parts):
        b = float(base.get(stat, 0) or 0)
        raw = float(raw_base.get(stat, b) or 0)
        p = float(parts.get(stat, 0) or 0)
        subtotal = b + p

        a = 0.0
        if av is not None and stat in _AVATAR_STAT_MAP:
            flat_key, pct_key = _AVATAR_STAT_MAP[stat]
            flat = float(getattr(av, flat_key, 0.0) or 0.0)
            pct = float(getattr(av, pct_key, 0.0) or 0.0)
            a = flat + subtotal * pct
            if stat in methods:
                a = getattr(av, methods[stat])(subtotal) - subtotal

        total = subtotal + a
        stats[stat] = round(total)
        breakdown[stat] = {"base": round(raw), "level": round(b - raw),
                           "parts": round(p), "avatar": round(a),
                           "total": round(total)}

    out = deepcopy(resolved)
    if include_parts and "main_frame" in resolved:
        from utils.bey_components import assemble
        if assembled is None:
            assembled, _ = assemble(profile, resolved)
        out["component_snapshot"] = assembled["component_snapshot"]
    out["stats"] = stats
    out["level"] = level
    breakdown["_level"] = level
    return out, breakdown, level, base, parts


async def effective_blade(user_id: int, profile: Optional[dict] = None,
                    blade: Optional[dict] = None,
                    include_parts: bool = True,
                    include_avatar: bool = True) -> tuple[dict, dict, object]:
    """The blade a player actually fights with.

    Returns (blade, breakdown, avatar_bonuses):
      blade      — a COPY with parts and avatar stat bonuses folded in
      breakdown  — {stat: {"base", "parts", "avatar", "total"}} for display
      avatar_bonuses — the full object, for callers that honour timed effects

    `include_parts=False` is used for boss copies: a copy is a fixed roll, and
    letting parts stack on top would make a farmed copy stronger than the boss
    it came from.
    """
    from utils.database import get_user
    profile = profile if profile is not None else await get_user(user_id)

    if blade is None:
        try:
            from cogs.battle.boss import boss_copy as bcopy
            blade, copy = await bcopy.equipped_blade(user_id, profile=profile)
            if copy is not None:
                include_parts = False
        except Exception as e:                       # noqa: BLE001
            log.debug("couldn't resolve equipped blade for %s: %s", user_id, e)
            blade = None
    if not blade:
        return {}, {}, (await avatar_bonuses(user_id, profile)) if include_avatar else None

    av = (await avatar_bonuses(user_id, profile)) if include_avatar else None
    out, breakdown, _lvl, _base, _parts = assemble_blade_stats(
        profile, blade, include_parts=include_parts, av=av
    )
    return out, breakdown, av


async def effective_hp(user_id: int, base_hp: float,
                 av=None) -> float:
    """Starting HP including the avatar's HP bonus."""
    av = av if av is not None else await avatar_bonuses(user_id)
    if av is None:
        return base_hp
    try:
        return float(av.apply_hp_bonus(base_hp))
    except Exception:                                # noqa: BLE001
        return base_hp


def summary_lines(breakdown: dict) -> list[str]:
    """Human-readable '+N from parts, +N from avatar' lines, only for stats
    that actually changed — so an unmodified card stays clean."""
    out = []
    for stat in ("attack", "defense", "stamina", "special"):
        d = breakdown.get(stat)
        if not d:
            continue
        extra = d.get("level", 0) + d["parts"] + d["avatar"]
        # `!= 0`, not `<= 0`. This used to skip any stat whose total change was
        # negative, so a part's downside vanished from the very breakdown that
        # exists to explain where a number came from — the player saw the
        # lowered stat and no reason for it. A part that trades -120 Stamina
        # for +120 Attack has to say both halves out loud.
        if extra == 0:
            continue
        bits = []
        if d.get("level"):
            bits.append(f"{d['level']:+} level")
        if d["parts"]:
            bits.append(f"{d['parts']:+} parts")
        if d["avatar"]:
            bits.append(f"{d['avatar']:+} avatar")
        out.append(f"{stat.title()} {d['total']} ({', '.join(bits)})")
    return out


def hp_adjustment(breakdown: dict) -> int:
    """Keep legacy positive growth while applying negative replacement HP."""
    parts = float(breakdown.get("parts", 0))
    other = float(breakdown.get("total", 0)) - float(breakdown.get("base", 0)) - parts
    return int(max(0, other + max(0, parts)) + min(0, parts))


async def level_hp_gain(user_id, blade: Optional[dict]) -> int:
    """Level/part adjustment in battle HP units, with each stat worth 15 HP.

    Avatar HP boosts are handled after conversion, separately from stat gains.
    Kept for display callers; the session snapshots its effective pool directly.
    """
    try:
        from utils.hp_system import max_hp_for_blade
        from utils.database import get_user
        profile = await get_user(int(user_id))
        effective, _, _ = await effective_blade(int(user_id), profile=profile, blade=blade,
                                               include_avatar=False, include_parts=not bool(profile.get('active_copy')))
        return max_hp_for_blade(effective) - max_hp_for_blade(blade)
    except Exception:                                    # noqa: BLE001
        return 0


async def battle_pool(user_id, blade: Optional[dict]) -> int:
    """The HP this bey really fights with. What a card should print."""
    from utils.hp_system import max_hp_for_blade
    import math
    from utils.database import get_user
    from cogs.battle.type_gimmicks import passive_stat_multiplier
    profile = await get_user(int(user_id))
    # Owned cards pass an effective blade, whose HP already includes growth
    # and replacement components. Resolve official cards from their authored
    # definition before applying the current loadout once. Rolled copies keep
    # their supplied stats and skip progression/components below.
    if blade and blade.get('level') and not profile.get('active_copy'):
        from utils.character_registry import REGISTRY
        canonical = REGISTRY.find_bey(blade.get('id') or blade.get('name', ''))
        if canonical:
            blade = canonical
    effective, _, _ = await effective_blade(int(user_id), profile=profile, blade=blade,
                                            include_avatar=False, include_parts=not bool(profile.get('active_copy')))
    pool = max_hp_for_blade(effective)
    av = await avatar_bonuses(int(user_id))
    if av is not None:
        pool = int(av.apply_hp_bonus(pool))
    return max(1, math.floor(pool * passive_stat_multiplier(effective.get('type'), 'hp')))
