"""Session-local Storm Spriggan CS (Corrupted Form) & Corruption Boost system.

All state lives on ``session.corruption_states`` for a single battle and never
mutates ``beys/storm_spriggan.json`` or the shared CharacterRegistry cache.
Stats and special multipliers are resolved dynamically per battle tick.
"""
from __future__ import annotations

import copy
import math
import re
from typing import Any, Optional

import discord

from .constants import MOVE_ATTACK, MOVE_DEFENSE, MOVE_SPECIAL
from utils import corruption_progress as progress

CORRUPTED_NAME = "Storm Spriggan CS"
CORRUPTED_ASSET_KEY = "storm_spriggan_cs"
BASE_BEY_ID = "BB083"
BASE_BEY_NAME = "Storm Spriggan"

HIT_UNLOCK_THRESHOLD = 1
STAGE1_TURNS = 20
STAGE2_TURNS = 10
SPECIAL_TURN_DRAIN = 10

STAGE1_STAT_MULT = 2.0      # +100% base stats
STAGE2_STAT_MULT = 1.7      # +70% on top of corrupted-form stats (3.4x total)
CORRUPTED_MOVE_MULT = 4.0   # 4x base move strength
STAGE2_EFFECT_MULT = 5.0    # +400% special effect scaling (5x total)

CORRUPTED_MOVES = {
    MOVE_SPECIAL: "Abyssal Counter Break",
    MOVE_ATTACK: "Crimson Eclipse Launch",
    MOVE_DEFENSE: "Shadow Crux Overdrive",
}

_CORRUPTED_QUERIES = frozenset({
    "storm spriggan cs",
    "corrupted storm spriggan",
    "cs storm spriggan",
})


def _norm(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", " ", str(text or "").strip().lower())
    return " ".join(s.split())


def has_corruption_access(user_or_id: Any) -> bool:
    """True only for bot owner(s) and explicitly granted user IDs."""
    from cogs.admin.actions import has_corruption_access as _admin_has_access
    return _admin_has_access(user_or_id)


def is_corrupted_query(query: str) -> bool:
    """Return True if a lookup query targets Storm Spriggan CS."""
    return _norm(query) in _CORRUPTED_QUERIES


def is_storm_spriggan(blade: Optional[dict]) -> bool:
    """Single-Bey gate: strictly BB083 / Storm Spriggan (excludes Storm Spriggan X)."""
    if not isinstance(blade, dict):
        return False
    if str(blade.get("id") or "").upper() == BASE_BEY_ID:
        return True
    base = _norm(blade.get("base_name") or blade.get("name") or "")
    return base == "storm spriggan"


def _corrupted_special_block(base_sm: Optional[dict]) -> dict:
    sm = copy.deepcopy(base_sm) if isinstance(base_sm, dict) else {}
    sm["name"] = CORRUPTED_MOVES[MOVE_SPECIAL]
    sm["description"] = (
        "Dark corruption erupts through Spriggan's core at 4x power. "
        "The next hit taken is reflected back (100% base, 500% with Corruption Boost) "
        "— drains 10 turns of Corrupted Form."
    )
    if isinstance(sm.get("damage_per_hit"), list):
        sm["damage_per_hit"] = [
            int(math.ceil(float(v) * CORRUPTED_MOVE_MULT)) for v in sm["damage_per_hit"]
        ]
    elif "damage_per_hit" in sm:
        sm["damage_per_hit"] = int(math.ceil(float(sm["damage_per_hit"]) * CORRUPTED_MOVE_MULT))
    else:
        sm["damage_per_hit"] = 260
    if "total_damage" in sm:
        sm["total_damage"] = int(math.ceil(float(sm["total_damage"]) * CORRUPTED_MOVE_MULT))
    else:
        sm["total_damage"] = 260
    sm["flavour_texts"] = [
        "🌑 **Abyssal Counter Break** — Storm Spriggan CS tears open the arena with dark counter fury!"
    ]
    return sm


def build_corrupted_info_blade(base_blade: Optional[dict] = None) -> dict:
    """Build a fresh non-mutating Storm Spriggan CS card dict for authorized viewers."""
    if base_blade is None:
        from utils.database import get_beyblade
        base_blade = get_beyblade(BASE_BEY_NAME) or {}
    cs = copy.deepcopy(base_blade)
    cs["name"] = CORRUPTED_NAME
    cs["base_name"] = BASE_BEY_NAME
    cs["asset_key"] = CORRUPTED_ASSET_KEY
    cs["active_asset_name"] = CORRUPTED_ASSET_KEY
    cs["description"] = (
        "Forbidden Corrupted resonance of Storm Spriggan. Unlocks after 1 battle hit "
        "for 20 turns (+100% base stats, 4x corrupted moveset) and unleashes Corruption Boost "
        "(+70% all stats, 5x special effect scaling) for 10 turns."
    )
    stats = dict(cs.get("stats") or {})
    for stat in ("attack", "defense", "stamina", "special"):
        if stat in stats:
            stats[stat] = int(round(float(stats[stat]) * STAGE1_STAT_MULT))
    cs["stats"] = stats
    cs["special_move"] = _corrupted_special_block(cs.get("special_move"))
    cs["abilities"] = [
        {
            "name": "Corruption Boost",
            "trigger": "active",
            "description": (
                "Replaces Spriggan Layer while in Storm Spriggan CS. Once per battle for 10 turns: "
                "+70% all stats dynamically on top of Corrupted Form and +400% (5x) special effect scaling. "
                "Corrupted Moves: Abyssal Counter Break (4x Special, -10 turns), "
                "Crimson Eclipse Launch (4x Attack), Shadow Crux Overdrive (4x Defense)."
            ),
        },
        {
            "name": CORRUPTED_MOVES[MOVE_SPECIAL],
            "trigger": "on_special",
            "description": (
                "Reflects 100% of the next hit taken (500% during Corruption Boost). "
                "Executing a Special drains 10 turns from Corrupted Form."
            ),
        },
    ]
    cs["ability"] = copy.deepcopy(cs["abilities"][0])
    return cs


# ── Session state helpers ────────────────────────────────────────────────────

def states(session: Any) -> dict[str, dict]:
    # Static ability validation/compilation intentionally has no battle.
    if session is None:
        return {}
    st = getattr(session, "corruption_states", None)
    if st is None:
        st = {}
        session.corruption_states = st
    return st


def state_for(session: Any, key: str) -> Optional[dict]:
    return states(session).get(str(key))


def init_session(session: Any) -> None:
    """Initialize corruption tracking for eligible granted Storm Spriggan players."""
    session.corruption_states = {}
    blades = getattr(session, "blades", {}) or {}
    is_npc = getattr(session, "_is_npc", lambda _k: False)
    for key, blade in blades.items():
        if is_npc(key):
            continue
        legacy = is_storm_spriggan(blade) and has_corruption_access(key)
        iid = (blade.get("component_snapshot") or {}).get("instance_id")
        profile = getattr(session, "_prefetch", {}).get(str(key), {}).get("profile") or {}
        record = progress.owned_record(profile, iid) if iid else None
        earned = record if progress.ready(record) else None
        if not legacy and not earned:
            continue
        config = progress.form(earned) if not legacy else None
        session.corruption_states[str(key)] = {
            "legacy": legacy,
            "instance_id": iid if not legacy else None,
            "form": config.code if config else "CS",
            "hit_threshold": config.hits if config else HIT_UNLOCK_THRESHOLD,
            "form_turns": config.turns if config else STAGE1_TURNS,
            "stat_mult": config.stat_mult if config else STAGE1_STAT_MULT,
            "move_mult": config.move_mult if config else CORRUPTED_MOVE_MULT,
            "boost_level": progress.boost_level(earned) if config else progress.BOOST_MAX,
            "boost_mult": (1 + progress.BOOST_STEP * progress.boost_level(earned)) if config else STAGE2_STAT_MULT,
            "hits_count": 0,
            "unlocked": False,
            "corruption_used": False,
            "is_corrupted": False,
            "corruption_turns_remaining": 0,
            "corruption_boost_active": False,
            "boost_turns_remaining": 0,
            "corruption_boost_used": False,
            "base_snapshot": {
                "name": blade.get("name", BASE_BEY_NAME),
                "image_url": blade.get("image_url"),
                "active_asset_name": blade.get("active_asset_name"),
                "special_move": copy.deepcopy(blade.get("special_move")),
                "abilities": copy.deepcopy(blade.get("abilities")),
                "ability": copy.deepcopy(blade.get("ability")),
            },
        }


def is_corrupted(session: Any, key: str) -> bool:
    st = state_for(session, key)
    return bool(st and st.get("is_corrupted"))


def is_boost_active(session: Any, key: str) -> bool:
    st = state_for(session, key)
    return bool(st and st.get("is_corrupted") and st.get("corruption_boost_active"))


def can_activate_stage1(session: Any, key: str) -> bool:
    st = state_for(session, key)
    return bool(
        st
        and st.get("unlocked")
        and not st.get("is_corrupted")
        and not st.get("corruption_used")
    )


def can_activate_stage2(session: Any, key: str) -> bool:
    st = state_for(session, key)
    return bool(
        st
        and st.get("is_corrupted")
        and not st.get("corruption_boost_active")
        and not st.get("corruption_boost_used")
        and st.get("boost_level", progress.BOOST_MAX) > 0
    )


def active_button_for(session: Any) -> Optional[tuple[str, str]]:
    """Return (player_key, mode) if any granted player in the session has an available button."""
    s1 = [key for key in states(session) if can_activate_stage1(session, key)]
    s2 = [key for key in states(session) if can_activate_stage2(session, key)]
    if s1 and s2:
        return (s1[0], "mixed")
    if s2:
        return (s2[0], "stage2")
    if s1:
        return (s1[0], "stage1")
    return None


def move_display_name(session: Any, key: str, move: str) -> Optional[str]:
    if not is_corrupted(session, key):
        return None
    if is_legacy(session, key):
        return CORRUPTED_MOVES.get(move)
    if move == MOVE_SPECIAL:
        return "Corrupted " + str((session.blades[key].get("special_move") or {}).get("name", "Special"))
    return {MOVE_ATTACK: "Corrupted Attack", MOVE_DEFENSE: "Corrupted Defense"}.get(move)


def is_legacy(session, key):
    st = state_for(session, key)
    return bool(st and st.get("legacy", True))


def move_multiplier(session, key):
    st = state_for(session, key)
    return float(st.get("move_mult", CORRUPTED_MOVE_MULT)) if is_corrupted(session, key) else 1.0


def stat_multiplier(session, key):
    st = state_for(session, key)
    if not is_corrupted(session, key):
        return 1.0
    return float(st.get("stat_mult", STAGE1_STAT_MULT)) * (
        float(st.get("boost_mult", STAGE2_STAT_MULT)) if is_boost_active(session, key) else 1.0)


def hp_multiplier(session, key):
    # Legacy CS never altered the HP capacity; keep it unchanged.
    return stat_multiplier(session, key) if not is_legacy(session, key) else 1.0


def _display(session, key):
    st = state_for(session, key)
    if is_legacy(session, key):
        return CORRUPTED_NAME
    return f"{st['base_snapshot']['name']} {st['form']}"


# ── Hit tracking ─────────────────────────────────────────────────────────────

def record_round_hits(
    session: Any,
    k1: str,
    k2: str,
    m1: str,
    m2: str,
    committed_damage: dict[str, int],
    counter_p1: int,
    counter_p2: int,
    logs: list[str],
    *,
    landed_hits=None,
    landed_counters=None,
) -> None:
    """Count committed contacts for earned forms; preserve legacy CS rules."""
    dodged = getattr(session, "_dodged_this_round", {}) or {}
    for key, other, my_move, their_move, my_counter, their_counter in (
        (k1, k2, m1, m2, counter_p2, counter_p1),
        (k2, k1, m2, m1, counter_p1, counter_p2),
    ):
        st = state_for(session, key)
        if not st or st.get("corruption_used") or st.get("is_corrupted"):
            continue
        if not is_legacy(session, key) and landed_hits is not None:
            counters = landed_counters or {}
            delta = sum(int(landed_hits.get(k, 0)) + int(counters.get(k, 0))
                        for k in (key, other))
        else:
            delta = 0
            # Hits dealt by user
            if committed_damage.get(key, 0) > 0:
                delta += 1
            elif is_legacy(session, key) and my_move in (MOVE_ATTACK, MOVE_SPECIAL) and not dodged.get(other, False):
                delta += 1
            if my_counter > 0:
                delta += 1
            # Hits received from enemy
            if committed_damage.get(other, 0) > 0:
                delta += 1
            elif is_legacy(session, key) and their_move in (MOVE_ATTACK, MOVE_SPECIAL) and not dodged.get(key, False):
                delta += 1
            if their_counter > 0:
                delta += 1
        if delta <= 0:
            continue
        st["hits_count"] += delta
        if not st["unlocked"] and st["hits_count"] >= st.get("hit_threshold", HIT_UNLOCK_THRESHOLD):
            st["unlocked"] = True
            logs.append(
                f"⚡ **Dark Resonance!** {st['base_snapshot']['name']} absorbed **{st['hits_count']}** battle clashes — "
                f"**{_display(session, key)}** transformation unlocked!"
            )


# ── Dynamic stats & effect multipliers ───────────────────────────────────────

def apply_stats(session: Any, key: str, stats: dict) -> None:
    """Apply Stage 1 (+50%) and Stage 2 (+30%) dynamically without mutating base stats."""
    st = state_for(session, key)
    if not st or not st.get("is_corrupted"):
        return
    mult = stat_multiplier(session, key)
    for stat in ("attack", "defense", "stamina"):
        if stat in stats:
            stats[stat] = stats[stat] * mult


def special_stat_for(session: Any, key: str, base_special: Optional[float]) -> Optional[float]:
    """Scale effective SPECIAL stat dynamically for Stage 1 and Stage 2."""
    if base_special is None:
        return None
    return float(base_special) * special_damage_multiplier(session, key)


def special_damage_multiplier(session: Any, key: str) -> float:
    """Return Stage 1 (2x) / Stage 2 (3.4x) Special-stat multiplier dynamically."""
    st = state_for(session, key)
    if not st or not st.get("is_corrupted"):
        return 1.0
    return stat_multiplier(session, key) if is_legacy(session, key) else stat_multiplier(session, key) * move_multiplier(session, key)


def special_effect_multiplier(session: Any, key: str) -> float:
    """Return 5.0 (+400%) while Stage 2 Corruption Boost is active, else 1.0."""
    return STAGE2_EFFECT_MULT if is_legacy(session, key) and is_boost_active(session, key) else 1.0


# ── Embeds & Stage transitions ───────────────────────────────────────────────

def _anime_embed(title: str, description: str, color: int = 0x7A0026) -> discord.Embed:
    return discord.Embed(title=title, description=description, color=color)


def activate_stage1(session: Any, key: str) -> tuple[bool, str, Optional[discord.Embed]]:
    """Transform Storm Spriggan -> Storm Spriggan CS (20 turns)."""
    key = str(key)
    if not can_activate_stage1(session, key):
        return False, "", None
    st = state_for(session, key)
    blade = session.blades.get(key)
    if not st or blade is None:
        return False, "", None

    st["is_corrupted"] = True
    st["corruption_turns_remaining"] = st.get("form_turns", STAGE1_TURNS)
    st["corruption_used"] = True

    if not is_legacy(session, key):
        name = _display(session, key)
        # Preserve authored names/abilities for Bey-specific runtime routing;
        # the panel uses corrupted move labels and the normal damage hooks.
        sync = getattr(session, "_sync_morph_hp", None)
        if sync:
            sync(key)
        message = (f"🌑 **{name}** awakened for {st['form_turns']} turns! "
                   f"+{round((st['stat_mult'] - 1) * 100)}% stats · {st['move_mult']:g}× move power")
        return True, message, _anime_embed(f"🌑 {name} awakened", message)

    blade["name"] = CORRUPTED_NAME
    blade["base_name"] = BASE_BEY_NAME
    blade["active_asset_name"] = CORRUPTED_ASSET_KEY
    blade["special_move"] = _corrupted_special_block(st["base_snapshot"].get("special_move"))

    log_line = (
        f"🌑 **CORRUPTED FORM AWAKENED!** **{CORRUPTED_NAME}** descends for "
        f"**{STAGE1_TURNS} turns**! (+100% Base Stats · 4x Moveset · Ability → **Corruption Boost**)"
    )
    embed = _anime_embed(
        f"🌑 {CORRUPTED_NAME} — CORRUPTED AWAKENING!",
        (
            "Crimson lightning fractures the stadium floor as **Storm Spriggan** surrenders to darkness!\n\n"
            f"• **Form:** `{CORRUPTED_NAME}` (**{STAGE1_TURNS} Turns**)\n"
            "• **Base Stats:** **+100%**\n"
            "• **Corrupted Moveset (4x Power):**\n"
            "  - **Abyssal Counter Break** *(Special — -10 Turns on use)*\n"
            "  - **Crimson Eclipse Launch** *(Attack)*\n"
            "  - **Shadow Crux Overdrive** *(Defense)*\n"
            "• **Ability:** **Corruption Boost** unlocked"
        ),
        color=0x8B0000,
    )
    return True, log_line, embed


def activate_stage2(session: Any, key: str) -> tuple[bool, str, Optional[discord.Embed]]:
    """Unleash Stage 2 Corruption Boost (10 turns, once per battle)."""
    key = str(key)
    if not can_activate_stage2(session, key):
        return False, "", None
    st = state_for(session, key)
    if not st:
        return False, "", None

    st["corruption_boost_active"] = True
    st["boost_turns_remaining"] = STAGE2_TURNS if is_legacy(session, key) else min(progress.BOOST_TURNS, st["corruption_turns_remaining"])
    st["corruption_boost_used"] = True

    if not is_legacy(session, key):
        sync = getattr(session, "_sync_morph_hp", None)
        if sync:
            sync(key)
        message = (f"⚡ **Corruption Boost Lv {st['boost_level']}** — "
                   f"+{round((st['boost_mult'] - 1) * 100)}% stats for {st['boost_turns_remaining']} turns!")
        return True, message, _anime_embed(f"⚡ {_display(session, key)}", message)

    log_line = (
        f"⚡ **CORRUPTION BOOST UNLEASHED!** **{CORRUPTED_NAME}** surges for "
        f"**{STAGE2_TURNS} turns**! (+70% All Stats · +400% [5x] Special Effects)"
    )
    embed = _anime_embed(
        f"⚡ {CORRUPTED_NAME} — CORRUPTION BOOST!",
        (
            "Dark aura compresses into a blinding crimson core — **Corruption Boost** erupts!\n\n"
            f"• **Duration:** **{STAGE2_TURNS} Turns** *(Once per battle)*\n"
            "• **All Stats:** **+70%** on top of Corrupted Form\n"
            "• **Special Effect Amplification:** **+400%** (**5x** scaling — e.g. `100%` reflect → `500%`)"
        ),
        color=0xB3003B,
    )
    return True, log_line, embed


def _strip_stage2(st: dict) -> bool:
    was_active = bool(st.get("corruption_boost_active"))
    st["corruption_boost_active"] = False
    st["boost_turns_remaining"] = 0
    return was_active


def expire_corruption(session: Any, key: str, reason: str = "duration") -> tuple[list[str], list[discord.Embed]]:
    """Immediately end Stage 1 + strip Stage 2 and revert blade to normal Storm Spriggan."""
    key = str(key)
    st = state_for(session, key)
    if not st or not st.get("is_corrupted"):
        return [], []
    boost_ended = _strip_stage2(st)
    st["is_corrupted"] = False
    st["corruption_turns_remaining"] = 0

    if not is_legacy(session, key):
        sync = getattr(session, "_sync_morph_hp", None)
        if sync:
            sync(key)
        message = f"🌘 **{_display(session, key)}** corruption expired ({reason})."
        return [message], [_anime_embed("Corruption faded", message)]
    blade = session.blades.get(key)
    snap = st.get("base_snapshot") or {}
    if blade is not None and snap:
        blade["name"] = snap.get("name", BASE_BEY_NAME)
        if snap.get("image_url") is not None:
            blade["image_url"] = snap["image_url"]
        if snap.get("active_asset_name") is not None:
            blade["active_asset_name"] = snap["active_asset_name"]
        else:
            blade.pop("active_asset_name", None)
        if snap.get("special_move") is not None:
            blade["special_move"] = copy.deepcopy(snap["special_move"])
        if snap.get("abilities") is not None:
            blade["abilities"] = copy.deepcopy(snap["abilities"])
        if snap.get("ability") is not None:
            blade["ability"] = copy.deepcopy(snap["ability"])

    logs = []
    if boost_ended:
        logs.append(f"💨 **Corruption Boost** stripped as **{CORRUPTED_NAME}** collapses!")
    logs.append(
        f"🌘 **Corruption Fades ({reason})** — **{CORRUPTED_NAME}** reverts back to **{BASE_BEY_NAME}**!"
    )
    embed = _anime_embed(
        f"🌘 {CORRUPTED_NAME} — CORRUPTION EXPIRED",
        (
            f"The dark aura shatters ({reason}). **{CORRUPTED_NAME}** reverts to **{BASE_BEY_NAME}** — "
            "all corrupted stats, abilities, and moves have returned to normal."
        ),
        color=0x4A4A58,
    )
    return logs, [embed]


def on_special_executed(session: Any, key: str) -> tuple[list[str], list[discord.Embed]]:
    """Deduct 10 turns immediately when executing a special move in Corrupted Form."""
    key = str(key)
    st = state_for(session, key)
    if not st or not st.get("is_corrupted") or not is_legacy(session, key):
        return [], []
    before = int(st.get("corruption_turns_remaining", 0))
    after = max(0, before - SPECIAL_TURN_DRAIN)
    st["corruption_turns_remaining"] = after

    logs = [
        f"⏳ **Abyssal Drain** — Executing **{CORRUPTED_MOVES[MOVE_SPECIAL]}** drains "
        f"**{SPECIAL_TURN_DRAIN} turns** from **{CORRUPTED_NAME}**! (`{after}` turns left)"
    ]
    embeds = [
        _anime_embed(
            f"⏳ {CORRUPTED_NAME} — ABYSSAL TURN DRAIN",
            (
                f"**{CORRUPTED_MOVES[MOVE_SPECIAL]}** tears through the corrupted core!\n"
                f"• **Turn Cost:** `-{SPECIAL_TURN_DRAIN} Turns` (`{before}` → `{after}` remaining)"
            ),
            color=0x6A0DAD,
        )
    ]
    if after == 0:
        exp_logs, exp_embeds = expire_corruption(session, key, reason="Special Move turn drain")
        logs.extend(exp_logs)
        embeds.extend(exp_embeds)
    return logs, embeds


def end_of_turn(session: Any, key: str) -> tuple[list[str], list[discord.Embed]]:
    """Decrement Stage 2 and Stage 1 timers at the end of each turn."""
    key = str(key)
    st = state_for(session, key)
    if not st or not st.get("is_corrupted"):
        return [], []

    logs: list[str] = []
    embeds: list[discord.Embed] = []

    if st.get("corruption_boost_active"):
        st["boost_turns_remaining"] = max(0, int(st.get("boost_turns_remaining", 0)) - 1)
        if st["boost_turns_remaining"] == 0:
            _strip_stage2(st)
            logs.append(f"⚡ **Corruption Boost** expired — **{_display(session, key)}**'s Stage 2 modifiers fade!")
            if not is_legacy(session, key):
                sync = getattr(session, "_sync_morph_hp", None)
                if sync:
                    sync(key)
            embeds.append(
                _anime_embed(
                    f"⚡ {_display(session, key)} — CORRUPTION BOOST FADED",
                    "Stage 2 **Corruption Boost** has ended; its temporary modifiers are stripped.",
                    color=0x5C3357,
                )
            )

    if st.get("is_corrupted"):
        st["corruption_turns_remaining"] = max(0, int(st.get("corruption_turns_remaining", 0)) - 1)
        if st["corruption_turns_remaining"] == 0:
            exp_logs, exp_embeds = expire_corruption(session, key, reason=f"{st.get('form_turns', STAGE1_TURNS)}-turn limit reached")
            logs.extend(exp_logs)
            embeds.extend(exp_embeds)

    return logs, embeds


def cleanup_on_ringout(session: Any, key: str) -> tuple[list[str], list[discord.Embed]]:
    """Auto-cleanup Stage 2 (and Stage 1) immediately if stability reaches 0."""
    st = state_for(session, key)
    if not st:
        return [], []
    if st.get("is_corrupted") or st.get("corruption_boost_active"):
        return expire_corruption(session, key, reason="stability reached 0")
    return [], []


def tags(session: Any, key: str) -> list[str]:
    """Compact status tags for battle panel & battle card chips."""
    st = state_for(session, key)
    if not st:
        return []
    if not st.get("is_corrupted"):
        if not is_legacy(session, key) and not st.get("corruption_used"):
            return [f"🌑{st['form']} {min(st['hits_count'], st['hit_threshold'])}/{st['hit_threshold']}"]
        return []
    out = [f"🌑{st.get('form', 'CS')}({st.get('corruption_turns_remaining', 0)}t)"]
    if st.get("corruption_boost_active"):
        out.append(f"⚡Boost({st.get('boost_turns_remaining', 0)}t)")
    return out
