"""Modular runtime for Wolborg (Custom Silver Ver.) — Strong Build (v2).

Follows the repo's session-local kit pattern (like ``draciel.py`` and
``requiem.py``) so existing Beyblades and 1v1/3v3 flows stay completely
untouched when Wolborg is not in the match.
"""
from __future__ import annotations

import math
from typing import Any, Optional
from . import unknown_rules

WOLBORG_ID = "wolborg_silver"
WOLBORG_KIT = "silver_v2"
SPECIAL_COST = 75
MAX_STACKS = 4

# Zero-Point Wing Engine tuning
INCOMING_ATK_REDUCTION = 0.25
SELF_RECOIL_REDUCTION = 0.30
LEFT_SPIN_STEAL_STA = 0.5
FREEZING_ORBIT_THRESHOLD = 0.40
FREEZING_ORBIT_DMG_BONUS = 0.20
FREEZING_ORBIT_DRAIN_REDUCTION = 0.6

# Permafrost Fang tuning
STACK_DEF_BONUS = 10
STACK_ATK_BONUS = 8
STACK_DRAIN_BONUS = 0.4
TRUE_FROST_REFLECT_PCT = 0.18
SUB_ZERO_MULT = 1.40

# Debuff tuning
CHILLED_TURNS = 2
CHILLED_BASE_ATK_MOD = -0.20
CHILLED_AWAKENED_ATK_MOD = -0.25
CHILLED_EXTRA_DRAIN = 0.5
FROZEN_LOCK_TURNS = 1
FROZEN_LOCK_RECOIL_MULT = 1.25

# Special Move tuning — Novae Rog: Absolute Zero Tempest
BASE_SPECIAL_HITS = 4
BASE_SPECIAL_HIT_DMG = 40
HIT4_DEF_IGNORE = 0.40
BASE_SIPHON_PCT = 0.18
BASE_STA_RECOVERY = 10.0

AWAKENED_HIT5_DMG = 72  # 180% of 40
AWAKENED_HIT5_DEF_IGNORE = 0.60
AWAKENED_HIT5_RECOIL_PCT = 0.20  # 14% effective after 30% recoil reduction
AWAKENED_SIPHON_PCT = 0.28
CRIT_MULT = 1.50


def is_wolborg(blade: Optional[dict]) -> bool:
    if not isinstance(blade, dict):
        return False
    return (
        str(blade.get("id") or "").strip().lower() == WOLBORG_ID
        or str(blade.get("wolborg_kit") or "").strip().lower() == WOLBORG_KIT
    )


def _is_left_spin(blade: Optional[dict]) -> bool:
    if not isinstance(blade, dict):
        return False
    return str(blade.get("spin_direction") or "").strip().lower() == "left"


def _default_state() -> dict[str, Any]:
    return {
        "state": "base",
        "permafrost_stacks": 0,
        "chilled_turns": 0,
        "chilled_atk_mod": 0.0,
        "chilled_drain_bonus": 0.0,
        "frozen_lock_turns": 0,
    }


def _sta_cap(sm, key: str) -> float:
    if sm is None:
        return 0.0
    if hasattr(sm, "cap_for"):
        return float(sm.cap_for(key))
    return float(sm.max_stamina.get(key, sm.stamina.get(key, 0.0)))


def _alive(session, key: str) -> bool:
    hp = float((getattr(session, "hp", {}) or {}).get(key, 0))
    sm = getattr(session, "stamina_manager", None)
    if sm is None:
        return hp > 0
    sta = float((sm.stamina or {}).get(key, 0.0))
    return hp > 0 and sta > 0.0


def _ensure_states(session) -> dict[str, dict[str, Any]]:
    states = getattr(session, "wolborg_states", None)
    if not isinstance(states, dict):
        states = {}
        session.wolborg_states = states
    for key in getattr(session, "blades", {}) or {}:
        if key not in states or not isinstance(states[key], dict):
            states[key] = _default_state()
    return states


def get_state(session, key: str) -> dict[str, Any]:
    states = _ensure_states(session)
    if key not in states:
        states[key] = _default_state()
    return states[key]


def owned(session, key: str) -> bool:
    blade = (getattr(session, "blades", {}) or {}).get(key)
    return is_wolborg(blade) or unknown_rules.copied_kit(blade, "wolborg_kit") == WOLBORG_KIT


def any_in_match(session) -> bool:
    return any(owned(session, k) for k in (getattr(session, "blades", {}) or {}))


def is_frozen_locked(session, key: str) -> bool:
    if not any_in_match(session):
        return False
    return int(get_state(session, key).get("frozen_lock_turns", 0) or 0) > 0


def is_chilled(session, key: str) -> bool:
    if not any_in_match(session):
        return False
    return int(get_state(session, key).get("chilled_turns", 0) or 0) > 0


def is_freezing_orbit(session, key: str) -> bool:
    if not owned(session, key) or not _alive(session, key):
        return False
    sm = getattr(session, "stamina_manager", None)
    if sm is None:
        return False
    cur = float(sm.stamina.get(key, 0.0))
    cap = _sta_cap(sm, key)
    return cap > 0 and (cur / cap) < FREEZING_ORBIT_THRESHOLD


def apply_stats(session, key: str, stats: dict[str, Any]) -> None:
    """Apply Permafrost Fang stack bonuses (+DEF/+ATK) and Chilled ATK debuff."""
    if not any_in_match(session):
        return
    st = get_state(session, key)
    if owned(session, key):
        stacks = max(0, min(MAX_STACKS, int(st.get("permafrost_stacks", 0) or 0)))
        if stacks > 0:
            stats["defense"] = stats.get("defense", 0) + stacks * STACK_DEF_BONUS
            stats["attack"] = stats.get("attack", 0) + stacks * STACK_ATK_BONUS
    if int(st.get("chilled_turns", 0) or 0) > 0:
        mod = float(st.get("chilled_atk_mod", 0.0) or 0.0)
        if mod != 0.0:
            stats["attack"] = max(0, stats.get("attack", 0) * (1.0 + mod))


def add_stack(session, key: str, logs: list[str], reason: str = "clash") -> bool:
    """Gain +1 Permafrost stack (max 4) while alive and stamina > 0."""
    if not owned(session, key) or not _alive(session, key):
        return False
    st = get_state(session, key)
    cur = int(st.get("permafrost_stacks", 0) or 0)
    if cur >= MAX_STACKS:
        return False
    st["permafrost_stacks"] = cur + 1
    new_val = st["permafrost_stacks"]
    logs.append(
        f"❄️ **Permafrost Fang** ({reason}) — **Wolborg** gains a stack "
        f"(**{new_val}/{MAX_STACKS}**: +{new_val * STACK_DEF_BONUS} DEF, "
        f"+{new_val * STACK_ATK_BONUS} ATK, +{new_val * STACK_DRAIN_BONUS:.1f} enemy drain)!"
    )
    if new_val == MAX_STACKS and st.get("state") == "base" and not unknown_rules.is_unknown(session, key):
        logs.append(
            "💠 **Absolute Zero Ready (4/4)!** Press **Awaken: Absolute Zero (4/4)** "
            "or attack normally for **Sub-Zero Counter**!"
        )
    return True


def can_awaken(session, key: str) -> bool:
    """True strictly when owner can press Awaken: Absolute Zero (4/4)."""
    if getattr(session, "finished", False) or unknown_rules.is_unknown(session, key):
        return False
    if not owned(session, key) or not _alive(session, key):
        return False
    st = get_state(session, key)
    return (
        st.get("state") == "base"
        and int(st.get("permafrost_stacks", 0) or 0) >= MAX_STACKS
    )


def awaken_button_owner(session) -> Optional[str]:
    for key in getattr(session, "blades", {}) or {}:
        if can_awaken(session, key):
            return key
    return None


def awaken(session, key: str, logs: Optional[list[str]] = None) -> tuple[bool, str]:
    """Activate Awakened state (re-checks HP, STA, stacks, and base state)."""
    if not can_awaken(session, key):
        return False, "❌ Cannot awaken right now (requires 4/4 stacks, Base state, HP > 0, and Stamina > 0)."
    st = get_state(session, key)
    st["state"] = "awakened"
    msg = (
        "🐺❄️ **AWAKENED: ABSOLUTE ZERO!** Silver permafrost erupts around **Wolborg** — "
        "4/4 stacks locked for **Novae Rog: Absolute Zero Tempest (Awakened)**!"
    )
    if logs is not None:
        logs.append(msg)
    return True, msg


def apply_chilled(session, target_key: str, *, awakened: bool = False, logs: Optional[list[str]] = None) -> None:
    from .unknown_org import active as divine_immune
    if divine_immune(session, target_key):
        return
    st = get_state(session, target_key)
    new_mod = CHILLED_AWAKENED_ATK_MOD if awakened else CHILLED_BASE_ATK_MOD
    st["chilled_turns"] = CHILLED_TURNS
    # Never downgrade an active awakened Chill to base Chill
    if st.get("chilled_atk_mod", 0.0) == 0.0 or new_mod < float(st.get("chilled_atk_mod", 0.0)):
        st["chilled_atk_mod"] = new_mod
    st["chilled_drain_bonus"] = CHILLED_EXTRA_DRAIN
    if logs is not None:
        pct = int(round(abs(st["chilled_atk_mod"]) * 100))
        logs.append(
            f"🥶 **Chilled** — opponent suffers **-{pct}% ATK** and "
            f"**+{CHILLED_EXTRA_DRAIN:g} clash STA drain** for **{CHILLED_TURNS} turns**!"
        )


def apply_frozen_lock(session, target_key: str, logs: Optional[list[str]] = None) -> None:
    from .unknown_org import active as divine_immune
    if divine_immune(session, target_key):
        return
    st = get_state(session, target_key)
    st["frozen_lock_turns"] = FROZEN_LOCK_TURNS
    if logs is not None:
        logs.append(
            f"🧊 **Frozen Lock!** Opponent's passive healing is **disabled** and "
            f"recoil taken is **+25%** for **{FROZEN_LOCK_TURNS} turn**!"
        )


def mitigate_incoming_attack(session, defender_key: str, move: str, damage: int, logs: list[str]) -> int:
    """Zero-Point Wing Engine: reduce incoming Attack damage taken by 25%."""
    if move != "attack" or damage <= 0 or not owned(session, defender_key):
        return damage
    reduced = max(1, int(round(damage * (1.0 - INCOMING_ATK_REDUCTION))))
    saved = damage - reduced
    if saved > 0:
        logs.append(
            f"🪶 **Zero-Point Wing Engine** — **Wolborg** deflects **{saved}** "
            f"incoming Attack damage (-25%)!"
        )
    return reduced


def adjust_recoil(session, key: str, recoil: float, logs: Optional[list[str]] = None) -> float:
    """Apply Zero-Point Wing Engine (-30% self-recoil) and Frozen Lock (+25% recoil taken)."""
    if recoil <= 0:
        return 0.0
    val = float(recoil)
    if owned(session, key):
        val *= (1.0 - SELF_RECOIL_REDUCTION)
    if is_frozen_locked(session, key):
        val *= FROZEN_LOCK_RECOIL_MULT
        if logs is not None:
            logs.append("🧊 **Frozen Lock** amplifies recoil taken by **+25%**!")
    return max(0.0, val)


def apply_recoil_hp(session, key: str, raw_recoil: float, logs: list[str], source: str = "Recoil") -> int:
    """Apply adjusted recoil HP damage to ``key`` and immediately check KO."""
    adj = adjust_recoil(session, key, raw_recoil, logs=logs)
    dmg = int(round(adj))
    if dmg <= 0:
        return 0
    hp = session.hp
    before = int(hp.get(key, 0))
    from .combat_rules import commit_hp_damage
    actual = commit_hp_damage(session, key, dmg)
    if actual > 0:
        bname = (session.blades.get(key) or {}).get("name", "Bey")
        logs.append(f"💥 **{source}** — **{bname}** takes **{actual}** self-recoil damage!")
        if hp[key] <= 0:
            logs.append(f"💀 **{bname}** is knocked out by recoil!")
    return actual


def true_frost_reflect(session, defender_key: str, attacker_key: str, raw_dmg: int, logs: list[str]) -> int:
    """Permafrost Fang: reflect 18% of raw incoming dmg as True Damage (ignores DEF).

    Immediately checks KO on attacker after applying reflect damage.
    """
    if raw_dmg <= 0 or not owned(session, defender_key):
        return 0
    if float(session.hp.get(attacker_key, 0)) <= 0:
        return 0
    reflect = max(1, math.ceil(raw_dmg * TRUE_FROST_REFLECT_PCT))
    hp = session.hp
    before = int(hp.get(attacker_key, 0))
    from .combat_rules import commit_hp_damage
    actual = commit_hp_damage(session, attacker_key, reflect)
    if actual > 0:
        attacker_name = (session.blades.get(attacker_key) or {}).get("name", "Opponent")
        logs.append(
            f"🪞❄️ **True Frost Reflect** — **Wolborg** bounces **{actual}** True Damage "
            f"(18% raw, ignores DEF) back to **{attacker_name}**!"
        )
        if hp[attacker_key] <= 0:
            logs.append(f"💥 **KO!** **{attacker_name}** shatters from **True Frost Reflect**!")
    return actual


def apply_left_spin_steal(session, k1: str, k2: str, logs: list[str]) -> None:
    """Steal +0.5 STA/turn from Left-Spin opponents during clash resolution.

    STRICT GUARD: ONLY executes if BOTH Beys have stamina > 0 and hp > 0.
    """
    sm = getattr(session, "stamina_manager", None)
    if sm is None:
        return
    from .unknown_org import active as divine_immune
    for wkey, okey in ((k1, k2), (k2, k1)):
        if divine_immune(session, okey) or not owned(session, wkey):
            continue
        if not _is_left_spin((session.blades or {}).get(okey)):
            continue
        if not (_alive(session, wkey) and _alive(session, okey)):
            continue
        opp_sta = float(sm.stamina.get(okey, 0.0))
        steal = min(LEFT_SPIN_STEAL_STA, opp_sta)
        if steal <= 0:
            continue
        sm.stamina[okey] = max(0.0, round(opp_sta - steal, 2))
        cap = _sta_cap(sm, wkey)
        cur = float(sm.stamina.get(wkey, 0.0))
        new_cur = min(cap, round(cur + steal, 2)) if cap > 0 else round(cur + steal, 2)
        gained = round(new_cur - cur, 2)
        sm.stamina[wkey] = new_cur
        logs.append(
            f"🌀❄️ **Zero-Point Wing Engine** — **Wolborg** steals **{gained:g} STA** "
            f"from Left-Spin opponent!"
        )


def apply_clash_stamina_modifiers(session, k1: str, k2: str, logs: list[str]) -> None:
    """Apply Permafrost extra enemy drain, Chilled extra drain, and Freezing Orbit reduction."""
    sm = getattr(session, "stamina_manager", None)
    if sm is None:
        return
    for wkey, okey in ((k1, k2), (k2, k1)):
        if not _alive(session, wkey):
            continue
        # Extra clash drain inflicted on opponent (Permafrost stacks + Chilled)
        if owned(session, wkey) and _alive(session, okey):
            wst = get_state(session, wkey)
            ost = get_state(session, okey)
            stacks = max(0, min(MAX_STACKS, int(wst.get("permafrost_stacks", 0) or 0)))
            extra = round(
                stacks * STACK_DRAIN_BONUS + (
                    float(ost.get("chilled_drain_bonus", 0.0) or 0.0)
                    if int(ost.get("chilled_turns", 0) or 0) > 0
                    else 0.0
                ),
                2,
            )
            if extra > 0:
                before = float(sm.stamina.get(okey, 0.0))
                sm.stamina[okey] = max(0.0, round(before - extra, 2))
        # Freezing Orbit drain reduction on Wolborg itself
        if is_freezing_orbit(session, wkey):
            cap = _sta_cap(sm, wkey)
            cur = float(sm.stamina.get(wkey, 0.0))
            if cur > 0:
                sm.stamina[wkey] = min(cap, round(cur + FREEZING_ORBIT_DRAIN_REDUCTION, 2)) if cap > 0 else round(cur + FREEZING_ORBIT_DRAIN_REDUCTION, 2)


def maybe_sub_zero_counter(
    session,
    attacker_key: str,
    defender_key: str,
    damage: int,
    logs: list[str],
) -> tuple[int, bool]:
    """On normal attack at 4 stacks in 'base' state, execute Sub-Zero Counter.

    Returns (new_damage, forced_crit).
    """
    if damage <= 0 or not owned(session, attacker_key) or not _alive(session, attacker_key):
        return damage, False
    st = get_state(session, attacker_key)
    mult = 1.0
    forced_crit = False

    if is_freezing_orbit(session, attacker_key):
        mult *= (1.0 + FREEZING_ORBIT_DMG_BONUS)
        logs.append("❄️ **Freezing Orbit** (<40% STA) — **+20% damage bonus**!")

    if st.get("state") == "base" and int(st.get("permafrost_stacks", 0) or 0) >= MAX_STACKS:
        st["permafrost_stacks"] = 0
        mult *= SUB_ZERO_MULT
        forced_crit = True
        logs.append(
            "🐺💥 **SUB-ZERO COUNTER!** **Wolborg** consumes all **4/4 Permafrost stacks** "
            "for **140% damage**, guaranteed **CRIT**, and applies **Chilled (2t)**!"
        )
        apply_chilled(session, defender_key, awakened=False, logs=logs)

    new_dmg = max(1, int(round(damage * mult)))
    if forced_crit:
        new_dmg = max(1, int(round(new_dmg * CRIT_MULT)))
    return new_dmg, forced_crit


def _mitigate_with_def_ignore(raw: float, defender_def: float, def_ignore: float) -> int:
    """Apply simplified DEF reduction with partial ignore (matching battle feel)."""
    eff_def = max(0.0, float(defender_def) * (1.0 - max(0.0, min(1.0, def_ignore))))
    reduction = eff_def * 0.25
    return max(5, int(round(raw - reduction)))


def resolve_special(
    session,
    mkey: str,
    okey: str,
    mblade: dict,
    oblade: dict,
    special_stat: Optional[float],
    defender_def: float,
    logs: list[str],
) -> tuple[int, dict[str, Any]]:
    """Execute Novae Rog: Absolute Zero Tempest (Base or Awakened).

    Returns (total_damage_to_defender, summary_dict).
    """
    from .damage_rules import special_scale

    st = get_state(session, mkey)
    is_awakened = (
        st.get("state") == "awakened"
        and int(st.get("permafrost_stacks", 0) or 0) >= MAX_STACKS
    )
    from . import corruption
    scale = special_scale(mblade, special_stat) * corruption.special_damage_multiplier(session, mkey)
    sm = getattr(session, "stamina_manager", None)

    if is_awakened:
        st["permafrost_stacks"] = 0
        st["state"] = "base"
        logs.append(
            "🐺❄️🌟 **NOVAE ROG: ABSOLUTE ZERO TEMPEST — AWAKENED!** "
            "*(Consumes 4/4 stacks and resets to Base)*"
        )
    else:
        logs.append("❄️🐺 **Novae Rog: Absolute Zero Tempest!**")

    total_dmg = 0
    hit_damages: list[int] = []
    for hit_n in range(BASE_SPECIAL_HITS):
        base = BASE_SPECIAL_HIT_DMG * scale
        ignore = HIT4_DEF_IGNORE if hit_n == (BASE_SPECIAL_HITS - 1) else 0.0
        dmg = _mitigate_with_def_ignore(base, defender_def, ignore)
        hit_damages.append(dmg)
        total_dmg += dmg
        extra_tag = " *(ignores 40% DEF)*" if ignore > 0 else ""
        logs.append(f"  💥 **Hit {hit_n + 1}/4** — **{dmg} dmg**{extra_tag}")

    finisher_dmg = 0
    recoil_taken = 0
    if is_awakened:
        base5 = AWAKENED_HIT5_DMG * scale * CRIT_MULT  # forced crit
        finisher_dmg = _mitigate_with_def_ignore(base5, defender_def, AWAKENED_HIT5_DEF_IGNORE)
        finisher_dmg = unknown_rules.vulnerability(session, okey, finisher_dmg, critical_strike=True)
        hit_damages.append(finisher_dmg)
        total_dmg += finisher_dmg
        logs.append(
            f"  🌟 **Hit 5/5 (Absolute Zero Finisher — CRIT!)** — "
            f"**{finisher_dmg} dmg** *(ignores 60% DEF)*"
        )

    # Apply damage to defender & immediately check KO before any recovery
    hp = session.hp
    before_def_hp = int(hp.get(okey, 0))
    from .combat_rules import commit_hp_damage
    actual_dmg = commit_hp_damage(session, okey, total_dmg)

    # Awakened finisher self-recoil (20% raw -> 14% effective after 30% reduction)
    if is_awakened and finisher_dmg > 0:
        raw_recoil = finisher_dmg * AWAKENED_HIT5_RECOIL_PCT
        recoil_taken = apply_recoil_hp(
            session, mkey, raw_recoil, logs,
            source="Absolute Zero Finisher Recoil",
        )

    # Stamina siphon (strictly blocked if Wolborg is KO'd or at 0 STA)
    siphoned = 0.0
    recovered = 0.0
    if sm is not None and _alive(session, mkey):
        opp_sta = float(sm.stamina.get(okey, 0.0))
        if opp_sta > 0:
            pct = AWAKENED_SIPHON_PCT if is_awakened else BASE_SIPHON_PCT
            siphoned = round(opp_sta * pct, 2)
            sm.stamina[okey] = max(0.0, round(opp_sta - siphoned, 2))
            cap = _sta_cap(sm, mkey)
            cur = float(sm.stamina.get(mkey, 0.0))
            new_cur = min(cap, round(cur + siphoned, 2)) if cap > 0 else round(cur + siphoned, 2)
            siphoned_gain = round(new_cur - cur, 2)
            sm.stamina[mkey] = new_cur
            logs.append(
                f"  🌀 **Tempest Siphon** — drained **{siphoned:g} STA** "
                f"({int(pct * 100)}%) from opponent (+{siphoned_gain:g} STA)!"
            )

        # +10 STA recovery (ONLY if Wolborg is alive with stamina > 0)
        if _alive(session, mkey) and not is_frozen_locked(session, mkey):
            cap = _sta_cap(sm, mkey)
            cur = float(sm.stamina.get(mkey, 0.0))
            new_cur = min(cap, round(cur + BASE_STA_RECOVERY, 2)) if cap > 0 else round(cur + BASE_STA_RECOVERY, 2)
            recovered = round(new_cur - cur, 2)
            sm.stamina[mkey] = new_cur
            if recovered > 0:
                logs.append(f"  ❄️ **Wing Engine Surge** — **Wolborg** recovers **+{recovered:g} STA**!")
    elif sm is not None:
        logs.append("  ⛔ **No Stamina Recovery** — Wolborg has 0 STA or is knocked out!")

    # Debuffs (only if defender is still standing — safe either way)
    apply_chilled(session, okey, awakened=is_awakened, logs=logs)
    if is_awakened:
        apply_frozen_lock(session, okey, logs=logs)

    return actual_dmg, {
        "awakened": is_awakened,
        "hits": hit_damages,
        "total_damage": total_dmg,
        "actual_damage": actual_dmg,
        "finisher_dmg": finisher_dmg,
        "recoil_taken": recoil_taken,
        "siphoned": siphoned,
        "recovered": recovered,
        "state_after": st["state"],
        "stacks_after": st["permafrost_stacks"],
    }


def end_round(session, logs: list[str]) -> None:
    """Decrement Chilled and Frozen Lock turns at the end of the debuffed Bey's turn."""
    if not any_in_match(session):
        return
    states = _ensure_states(session)
    for key, st in states.items():
        bname = ((session.blades or {}).get(key) or {}).get("name", "Bey")
        ct = int(st.get("chilled_turns", 0) or 0)
        if ct > 0:
            ct -= 1
            st["chilled_turns"] = ct
            if ct <= 0:
                st["chilled_atk_mod"] = 0.0
                st["chilled_drain_bonus"] = 0.0
                logs.append(f"🌬️ **{bname}** thawed out — **Chilled** expired.")
        ft = int(st.get("frozen_lock_turns", 0) or 0)
        if ft > 0:
            ft -= 1
            st["frozen_lock_turns"] = ft
            if ft <= 0:
                logs.append(f"🔓 **{bname}** broke free — **Frozen Lock** expired.")
