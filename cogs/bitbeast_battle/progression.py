"""Player persistence & progression for the standalone Bit Beast battle system."""

from __future__ import annotations

import random
from typing import Optional

from cogs.avatar.avatar_collection import stars as card_stars
from .engine import BattleUnit
from .species import SPECIES, all_species

MIN_LEVEL = 50
MAX_LEVEL = 100
MAX_TEAM_SIZE = 3
MOVESET_SIZE = 4


def xp_for_next_level(level: int) -> int:
    """XP required to advance from `level` to `level + 1`."""
    lvl = max(MIN_LEVEL, min(MAX_LEVEL - 1, int(level)))
    return 50 + (lvl - MIN_LEVEL) * 15


def ensure_state(profile: dict) -> dict:
    """Ensure `profile['bitbeast_battle']` exists with all expected keys."""
    state = profile.setdefault("bitbeast_battle", {})
    if not isinstance(state, dict):
        state = {}
        profile["bitbeast_battle"] = state
    state.setdefault("team", [])
    state.setdefault("movesets", {})
    state.setdefault("levels", {})
    state.setdefault("wins", 0)
    state.setdefault("losses", 0)
    return state


def owned_bitbeast_ids(profile: dict) -> list[str]:
    """Return all Bit Beast avatar IDs owned by the player in inventory order."""
    seen: list[str] = []
    for aid in profile.get("avatar_inventory", []):
        if aid in SPECIES and aid not in seen:
            seen.append(aid)
    return seen


def get_team_ids(profile: dict, *, max_team: int = MAX_TEAM_SIZE) -> list[str]:
    """Return the player's active Bit Beast team (auto-filling from owned Bit Beasts)."""
    state = ensure_state(profile)
    owned = owned_bitbeast_ids(profile)
    if not owned:
        return []
    owned_set = set(owned)
    valid = [
        aid for aid in dict.fromkeys(state.get("team", []))
        if aid in owned_set
    ]
    if not valid:
        valid = owned[:max_team]
    return valid[:max_team]


def set_team_ids(profile: dict, team_ids: list[str]) -> list[str]:
    """Validate and save up to 3 owned Bit Beast IDs as the active battle team."""
    state = ensure_state(profile)
    owned_set = set(owned_bitbeast_ids(profile))
    cleaned = list(dict.fromkeys(team_ids))
    if not cleaned:
        raise ValueError("Team must contain at least 1 Bit Beast.")
    if len(cleaned) > MAX_TEAM_SIZE:
        raise ValueError(f"Team can have at most {MAX_TEAM_SIZE} Bit Beasts.")
    for aid in cleaned:
        if aid not in SPECIES:
            raise ValueError(f"Unknown Bit Beast ID: {aid}")
        if aid not in owned_set:
            raise ValueError(f"You do not own **{SPECIES[aid].name}**.")
    state["team"] = cleaned
    return cleaned


def get_moveset(profile: dict, avatar_id: str) -> list[str]:
    """Return the 4 active move keys equipped for `avatar_id`."""
    species = SPECIES[avatar_id]
    state = ensure_state(profile)
    raw = state.get("movesets", {}).get(avatar_id)
    chosen: list[str] = []
    if isinstance(raw, list):
        for key in raw:
            if key in species.learnset and key not in chosen:
                chosen.append(key)
    for default_key in species.default_moves:
        if len(chosen) >= MOVESET_SIZE:
            break
        if default_key not in chosen:
            chosen.append(default_key)
    return chosen[:MOVESET_SIZE]


def set_moveset(profile: dict, avatar_id: str, move_keys: list[str]) -> list[str]:
    """Equip exactly 4 distinct moves from the Bit Beast's 14-move learnset."""
    if avatar_id not in SPECIES:
        raise ValueError(f"Unknown Bit Beast ID: {avatar_id}")
    species = SPECIES[avatar_id]
    unique = list(dict.fromkeys(move_keys))
    if len(unique) != MOVESET_SIZE:
        raise ValueError(f"You must equip exactly {MOVESET_SIZE} distinct moves.")
    for key in unique:
        if key not in species.learnset:
            raise ValueError(f"`{key}` is not in {species.name}'s learnset.")
    state = ensure_state(profile)
    state["movesets"][avatar_id] = unique
    return unique


def reset_moveset(profile: dict, avatar_id: str) -> list[str]:
    """Reset a Bit Beast's equipped moves to its 4 signature moves."""
    if avatar_id not in SPECIES:
        raise ValueError(f"Unknown Bit Beast ID: {avatar_id}")
    defaults = list(SPECIES[avatar_id].default_moves)
    state = ensure_state(profile)
    state["movesets"][avatar_id] = defaults
    return defaults


def get_level_info(profile: dict, avatar_id: str) -> tuple[int, int]:
    """Return `(level, xp)` for a Bit Beast (defaults to Lv.50, 0 XP)."""
    state = ensure_state(profile)
    entry = state.get("levels", {}).get(avatar_id, {})
    lvl = max(MIN_LEVEL, min(MAX_LEVEL, int(entry.get("level", MIN_LEVEL))))
    xp = max(0, int(entry.get("xp", 0)))
    return lvl, xp


def grant_xp(
    profile: dict,
    avatar_ids: list[str],
    amount: int,
) -> list[tuple[str, int, int]]:
    """Award battle XP to participating Bit Beasts and return `(aid, old_lv, new_lv)` level-ups."""
    if amount <= 0:
        return []
    state = ensure_state(profile)
    levels = state.setdefault("levels", {})
    level_ups: list[tuple[str, int, int]] = []
    for aid in dict.fromkeys(avatar_ids):
        if aid not in SPECIES:
            continue
        old_lvl, xp = get_level_info(profile, aid)
        lvl = old_lvl
        xp += amount
        while lvl < MAX_LEVEL:
            needed = xp_for_next_level(lvl)
            if xp < needed:
                break
            xp -= needed
            lvl += 1
        if lvl >= MAX_LEVEL:
            xp = 0
        levels[aid] = {"level": lvl, "xp": xp}
        if lvl > old_lvl:
            level_ups.append((aid, old_lvl, lvl))
    return level_ups


def record_battle_result(
    profile: dict,
    *,
    won: bool,
    participant_ids: list[str],
    xp_gain: int,
) -> dict:
    """Update win/loss record and grant battle XP."""
    state = ensure_state(profile)
    if won:
        state["wins"] = int(state.get("wins", 0)) + 1
    else:
        state["losses"] = int(state.get("losses", 0)) + 1
    level_ups = grant_xp(profile, participant_ids, xp_gain)
    return {"xp": xp_gain, "level_ups": level_ups}


def build_battle_units(
    profile: dict,
    *,
    max_team: int = MAX_TEAM_SIZE,
    equal_lv100: bool = False,
) -> list[BattleUnit]:
    """Instantiate BattleUnits from a player's profile."""
    units: list[BattleUnit] = []
    for aid in get_team_ids(profile, max_team=max_team):
        species = SPECIES[aid]
        lvl = MAX_LEVEL if equal_lv100 else get_level_info(profile, aid)[0]
        stars = card_stars(profile, aid)
        moves = get_moveset(profile, aid)
        units.append(
            BattleUnit.from_species(species, level=lvl, stars=stars, move_keys=moves)
        )
    return units


def build_ai_units(
    count: int = 1,
    *,
    level: int = MIN_LEVEL,
    stars: int = 5,
    rng: Optional[random.Random] = None,
) -> list[BattleUnit]:
    """Build an AI trainer team of `count` distinct Bit Beasts."""
    r = rng or random.Random()
    pool = all_species()
    chosen = r.sample(pool, min(max(1, count), len(pool)))
    units: list[BattleUnit] = []
    for sp in chosen:
        # Mix 2 signature moves + 2 Pokémon moves so AI fights showcase variety.
        sig = list(sp.default_moves[:2])
        extras = [k for k in sp.learnset[4:] if k not in sig]
        picked = sig + r.sample(extras, min(2, len(extras)))
        units.append(
            BattleUnit.from_species(sp, level=level, stars=stars, move_keys=picked)
        )
    return units
