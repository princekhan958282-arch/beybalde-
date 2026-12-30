"""Session-local Storm Spriggan CS (Corrupted Form) & Corruption Boost system.

Combat state lives on ``session.corruption_states``; only the permanent CS+
entitlement is saved to the player profile. Base Bey JSON/cache stay unchanged.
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
CS_PLUS_NAME = "Storm Spriggan CS+"
CS_PLUS_STAT_MULT = 2.3
CS_PLUS_BOOST_STACKS = 2
CS_PLUS_CYCLES = 4
INSTABILITY_HINTS = (
    "The dark aura flickers. Something is interfering with your resonance.",
    "A distant presence struggles to pull Spriggan back into the darkness.",
    "The chains binding your power to Unknown are beginning to crack.",
    "Unknown's connection is nearly severed. Awaken the darkness once more.",
)
CORRUPTED_ASSET_KEY = "storm_spriggan_cs"
BASE_BEY_ID = "BB083"
BASE_BEY_NAME = "Storm Spriggan"

HIT_UNLOCK_THRESHOLD = 1
STAGE1_TURNS = progress.CS.turns
STAGE2_TURNS = 10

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


def is_cs_plus_query(query: str) -> bool:
    return _norm(str(query).replace("+", " plus")) in {
        "storm spriggan cs plus", "cs plus storm spriggan",
        "corrupted storm spriggan plus",
    }


def is_corrupted_query(query: str) -> bool:
    """Return True if a lookup query targets Storm Spriggan CS."""
    return is_cs_plus_query(query) or _norm(query) in _CORRUPTED_QUERIES


def is_storm_spriggan(blade: Optional[dict]) -> bool:
    """Single-Bey gate: strictly BB083 / Storm Spriggan (excludes Storm Spriggan X)."""
    if not isinstance(blade, dict):
        return False
    if str(blade.get("id") or "").upper() == BASE_BEY_ID:
        return True
    base = _norm(blade.get("base_name") or blade.get("name") or "")
    return base == "storm spriggan"


def _corrupted_special_block(base_sm: Optional[dict], *, plus: bool = False) -> dict:
    sm = copy.deepcopy(base_sm) if isinstance(base_sm, dict) else {}
    sm["name"] = CORRUPTED_MOVES[MOVE_SPECIAL]
    sm["description"] = (
        "Dark corruption erupts through Spriggan's core at 4x power. "
        "The next hit taken is reflected back (100% base, 500% with Corruption Boost) "
        + ("— no Corruption turn cost." if plus else "— unstable Corruption fades after the round.")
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
        f"🌑 **Abyssal Counter Break** — {CS_PLUS_NAME if plus else CORRUPTED_NAME} tears open the arena with dark counter fury!"
    ]
    return sm


def build_corrupted_info_blade(base_blade: Optional[dict] = None, *, plus: bool = False) -> dict:
    """Build a fresh non-mutating Storm Spriggan CS card dict for authorized viewers."""
    if base_blade is None:
        from utils.database import get_beyblade
        base_blade = get_beyblade(BASE_BEY_NAME) or {}
    cs = copy.deepcopy(base_blade)
    cs["name"] = CS_PLUS_NAME if plus else CORRUPTED_NAME
    cs["base_name"] = BASE_BEY_NAME
    cs["asset_key"] = CORRUPTED_ASSET_KEY
    cs["active_asset_name"] = CORRUPTED_ASSET_KEY
    cs["description"] = (
        "Freed from Unknown's control. Unlocks after one battle hit; "
        "+130% stats and 4x corrupted moves for the rest of the battle."
        if plus else
        "Forbidden Corrupted resonance of Storm Spriggan. Unlocks after one battle hit "
        "(+100% stats, 4x corrupted moves). The dark resonance has become unstable."
    )
    stats = dict(cs.get("stats") or {})
    for stat in ("attack", "defense", "stamina", "special"):
        if stat in stats:
            stats[stat] = int(round(float(stats[stat]) * (CS_PLUS_STAT_MULT if plus else STAGE1_STAT_MULT)))
    cs["stats"] = stats
    cs["special_move"] = _corrupted_special_block(cs.get("special_move"), plus=plus)
    cs["abilities"] = [
        {
            "name": "Corruption Boost",
            "trigger": "active",
            "description": (
                "Two stacks, each +70% of corrupted-form stats, lasting until battle ends. "
                "5x Special effect scaling while boosted."
                if plus else
                "+70% stats on top of Corrupted Form and 5x Special effect scaling. "
                "Once per battle; fades when Corruption ends."
            ),
        },
        {
            "name": CORRUPTED_MOVES[MOVE_SPECIAL],
            "trigger": "on_special",
            "description": (
                "Reflects 100% of the next hit taken (500% during Corruption Boost). "
                + ("No turn cost." if plus else "The unstable form fades after the round.")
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
    manager = getattr(session, "stamina_manager", None)
    if manager is not None:
        manager.corruption_states = session.corruption_states
    from .fallen_empire_rules import corruption_blocked
    if corruption_blocked(session):
        # Prime Whisper also has a separate once-per-battle Corruption rule
        # that the generic ability engine can fire without the button.
        engine = getattr(session, "ability", None)
        if engine is not None:
            for key, blade in (getattr(session, "blades", None) or {}).items():
                if blade.get("id") != "BB170":
                    continue
                for rid, rule in engine._rules_for(blade, key):
                    if str(rule.get("_name", "")).startswith("Corruption") and rule.get("once") == "battle":
                        engine.once_fired.add((key, rid))
        return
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
        plus = bool(legacy and profile.get(progress.CS_PLUS_KEY) is True)
        session.corruption_states[str(key)] = {
            "legacy": legacy,
            "instance_id": iid if not legacy else None,
            "form": config.code if config else ("CS+" if plus else "CS"),
            "cs_plus": plus,
            "completed_cycles": 0,
            "boost_stacks": 0,
            "hit_threshold": config.hits if config else HIT_UNLOCK_THRESHOLD,
            "form_turns": config.turns if config else (None if plus else 1),
            "stat_mult": config.stat_mult if config else (CS_PLUS_STAT_MULT if plus else STAGE1_STAT_MULT),
            "move_mult": config.move_mult if config else CORRUPTED_MOVE_MULT,
            "stamina_cost_mult": config.stamina_cost_mult if config else 1.0,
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
        and (
            st.get("boost_stacks", 0) < CS_PLUS_BOOST_STACKS
            if st.get("cs_plus") else
            not st.get("corruption_boost_active") and not st.get("corruption_boost_used")
        )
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
    if st.get("cs_plus"):
        # Additive +70% of the CS+ statline per stack, never exponential.
        return CS_PLUS_STAT_MULT * (1 + (STAGE2_STAT_MULT - 1) * st.get("boost_stacks", 0))
    return float(st.get("stat_mult", STAGE1_STAT_MULT)) * (
        float(st.get("boost_mult", STAGE2_STAT_MULT)) if is_boost_active(session, key) else 1.0)


def _display(session, key):
    st = state_for(session, key)
    if is_legacy(session, key):
        return CS_PLUS_NAME if st.get("cs_plus") else CORRUPTED_NAME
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
    """Apply current form and Boost multipliers without mutating base stats."""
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
    """Return the current Corruption multiplier for effective Special stats."""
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


async def activate_stage1_live(session: Any, key: str) -> tuple[bool, str, Optional[discord.Embed]]:
    """Persist the fifth activation BEFORE showing its permanent awakening."""
    key = str(key)
    st = state_for(session, key)
    if not can_activate_stage1(session, key):
        return False, "", None
    if st.get("legacy") and not st.get("cs_plus") and st["completed_cycles"] >= CS_PLUS_CYCLES:
        from utils.database import mutate_user
        # User-bound legacy entitlement, never transferred to another player.
        # Also protected against stale whole-profile saves.
        def unlock(profile):
            profile[progress.CS_PLUS_KEY] = True
        await mutate_user(int(key), unlock, touch=False)
        st.update(cs_plus=True, form="CS+", form_turns=None,
                  stat_mult=CS_PLUS_STAT_MULT, corruption_boost_used=False,
                  boost_stacks=0)
        return activate_stage1(session, key, newly_awakened=True)
    return activate_stage1(session, key)


def activate_stage1(session: Any, key: str, *, newly_awakened: bool = False) -> tuple[bool, str, Optional[discord.Embed]]:
    """Activate the eligible form, including a previously persisted CS+."""
    key = str(key)
    if not can_activate_stage1(session, key):
        return False, "", None
    st = state_for(session, key)
    blade = session.blades.get(key)
    if not st or blade is None:
        return False, "", None
    # A fifth activation must go through the durable live path.
    if st.get("legacy") and not st.get("cs_plus") and st["completed_cycles"] >= CS_PLUS_CYCLES:
        return False, "", None

    st["is_corrupted"] = True
    st["corruption_turns_remaining"] = st.get("form_turns", STAGE1_TURNS)
    st["corruption_used"] = True

    if not is_legacy(session, key):
        name = _display(session, key)
        # Preserve authored names/abilities for Bey-specific runtime routing;
        # the panel uses corrupted move labels and the normal damage hooks.
        message = (f"🌑 **{name}** awakened for {st['form_turns']} turns! "
                   f"+{round((st['stat_mult'] - 1) * 100)}% combat stats (excluding HP) · {st['move_mult']:g}× move power"
                   + (f" · {st['stamina_cost_mult']:g}× stamina cost"
                      if st.get('stamina_cost_mult', 1) > 1 else ""))
        return True, message, _anime_embed(f"🌑 {name} awakened", message)

    plus = st.get("cs_plus", False)
    blade["name"] = _display(session, key)
    blade["base_name"] = BASE_BEY_NAME
    blade["active_asset_name"] = CORRUPTED_ASSET_KEY
    blade["special_move"] = _corrupted_special_block(st["base_snapshot"].get("special_move"), plus=plus)

    if newly_awakened:
        st["cs_plus_awakened_here"] = True
        message = (
            "The darkness no longer answers to Unknown.\n"
            "You have shattered his connection and claimed its power as your own.\n\n"
            "⚠️ **STORM SPRIGGAN CS+ UNLOCKED!**\n"
            "+130% stats · 4× moves · no Corruption turn limit · two permanent Boost stacks.\n"
            "This awakening is permanently yours."
        )
        return True, message, _anime_embed("🌑 STORM SPRIGGAN CS+ UNLOCKED!", message, color=0xB3003B)
    if plus:
        message = "🌑 **Storm Spriggan CS+ awakens!** +130% stats · 4× moves · lasts until battle ends."
        return True, message, _anime_embed("🌑 Storm Spriggan CS+ — AWAKENED", message)
    message = (
        "🌑 **CORRUPTED FORM AWAKENED!** Storm Spriggan CS surges with "
        "+100% stats and 4× moves. Its resonance is unstable this round."
    )
    return True, message, _anime_embed("🌑 Storm Spriggan CS — CORRUPTED AWAKENING!", message)


def awakening_final_dialogue(session: Any) -> Optional[discord.Embed]:
    """Unknown's final warning, only in the match that unlocked CS+."""
    if not any(st.get("cs_plus_awakened_here") for st in states(session).values()):
        return None
    return _anime_embed(
        "🌑 Unknown",
        "You may have broken our connection, but this is not the end. "
        "I will return for you. Until that day comes… wait for me.",
        color=0x4A004A,
    )


def activate_stage2(session: Any, key: str) -> tuple[bool, str, Optional[discord.Embed]]:
    """Unleash Corruption Boost, up to two permanent stacks for CS+."""
    key = str(key)
    if not can_activate_stage2(session, key):
        return False, "", None
    st = state_for(session, key)
    if not st:
        return False, "", None

    if st.get("cs_plus"):
        st["boost_stacks"] += 1
        st["corruption_boost_active"] = True
        st["boost_turns_remaining"] = None
        st["corruption_boost_used"] = st["boost_stacks"] >= CS_PLUS_BOOST_STACKS
        message = (f"⚡ **Corruption Boost {st['boost_stacks']}/2!** "
                   f"+{70 * st['boost_stacks']}% of CS+ stats · lasts until battle ends. "
                   "Special effects remain 5×.")
        return True, message, _anime_embed("⚡ Storm Spriggan CS+ — CORRUPTION BOOST", message)

    st["corruption_boost_active"] = True
    st["boost_turns_remaining"] = min(STAGE2_TURNS if is_legacy(session, key) else progress.BOOST_TURNS, st["corruption_turns_remaining"])
    st["corruption_boost_used"] = True

    if not is_legacy(session, key):
        message = (f"⚡ **Corruption Boost Lv {st['boost_level']}** — "
                   f"+{round((st['boost_mult'] - 1) * 100)}% combat stats (excluding HP) for {st['boost_turns_remaining']} turns!")
        return True, message, _anime_embed(f"⚡ {_display(session, key)}", message)

    log_line = (
        f"⚡ **CORRUPTION BOOST UNLEASHED!** **{CORRUPTED_NAME}** surges for "
        f"**{st['boost_turns_remaining']} turn**! (+70% All Stats · +400% [5x] Special Effects)"
    )
    embed = _anime_embed(
        f"⚡ {CORRUPTED_NAME} — CORRUPTION BOOST!",
        (
            "Dark aura compresses into a blinding crimson core — **Corruption Boost** erupts!\n\n"
            f"• **Duration:** **{st['boost_turns_remaining']} turn** *(Once per battle)*\n"
            "• **All Stats:** **+70%** on top of Corrupted Form\n"
            "• **Special Effect Amplification:** **+400%** (**5x** scaling — e.g. `100%` reflect → `500%`)"
        ),
        color=0xB3003B,
    )
    return True, log_line, embed


def _strip_stage2(st: dict) -> bool:
    was_active = bool(st.get("corruption_boost_active"))
    st["corruption_boost_active"] = False
    st["boost_stacks"] = 0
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

    name = _display(session, key)
    logs = []
    if boost_ended:
        logs.append(f"💨 **Corruption Boost** stripped as **{name}** collapses!")
    logs.append(
        f"🌘 **Corruption Fades ({reason})** — **{name}** reverts back to **{BASE_BEY_NAME}**!"
    )
    embed = _anime_embed(
        f"🌘 {name} — CORRUPTION EXPIRED",
        (
            f"The dark aura shatters ({reason}). **{name}** reverts to **{BASE_BEY_NAME}** — "
            "all corrupted stats, abilities, and moves have returned to normal."
        ),
        color=0x4A4A58,
    )
    return logs, [embed]


def on_special_executed(session: Any, key: str) -> tuple[list[str], list[discord.Embed]]:
    """Unstable CS lasts one complete round; CS+ has no Special turn cost."""
    return [], []


def end_of_turn(session: Any, key: str) -> tuple[list[str], list[discord.Embed]]:
    """Resolve unstable CS cycles or tick ordinary earned-form timers."""
    key = str(key)
    st = state_for(session, key)
    if not st or not st.get("is_corrupted"):
        return [], []

    if st.get("cs_plus"):
        return [], []  # Neither CS+ nor its Boost stacks have a turn limit.
    if st.get("legacy"):
        st["completed_cycles"] += 1
        hint = INSTABILITY_HINTS[min(st["completed_cycles"], CS_PLUS_CYCLES) - 1]
        logs, _ = expire_corruption(session, key, reason="unstable resonance")
        st["corruption_used"] = False
        logs.append(f"🌘 {hint}")
        return logs, [_anime_embed("🌘 Corruption instability", hint, color=0x4A4A58)]

    logs: list[str] = []
    embeds: list[discord.Embed] = []

    if st.get("corruption_boost_active"):
        st["boost_turns_remaining"] = max(0, int(st.get("boost_turns_remaining", 0)) - 1)
        if st["boost_turns_remaining"] == 0:
            _strip_stage2(st)
            logs.append(f"⚡ **Corruption Boost** expired — **{_display(session, key)}**'s Stage 2 modifiers fade!")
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
    if st.get("cs_plus"):
        out = ["🌑CS+ ∞"]
        if st.get("boost_stacks"):
            out.append(f"⚡Boost {st['boost_stacks']}/2 ∞")
        return out
    out = [f"🌑{st.get('form', 'CS')}({st.get('corruption_turns_remaining', 0)}t)"]
    if st.get("corruption_boost_active"):
        out.append(f"⚡Boost({st.get('boost_turns_remaining', 0)}t)")
    return out
