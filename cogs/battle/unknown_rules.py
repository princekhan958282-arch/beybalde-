"""Encounter-only rules for Unknown and Unknown CM in normal BattleSession."""
from __future__ import annotations

import math

IDS = frozenset({"STORY_UNKNOWN_REVENANT", "STORY_UNKNOWN_REVENANT_ABYSS"})
HEAL_LOCK_AFTER_TURN = 10
HEAL_LOCK_NAME = "Abyssal Dominion"
DEFENSE_BREAK_TURNS = 3
DEFENSE_BREAK_FACTOR = 0.5
SIPHON_INTERVAL = 3
SIPHON_STAMINA = 3.0
SIPHON_NAME = "Abyssal Siphon"


def is_unknown_blade(blade):
    return bool(blade and blade.get("id") in IDS and blade.get("story_unknown"))


def is_unknown(session, key):
    return is_unknown_blade(getattr(session, "blades", {}).get(key))


def copied_kit(blade, field):
    """A native passive provider, never a replacement identity or Special."""
    if is_unknown_blade(blade):
        return (blade.get("unknown_copied_kit") or {}).get(field)
    return None


def outgoing(session, key, damage):
    return math.ceil(damage * 1.5) if damage > 0 and is_unknown(session, key) else damage


def vulnerability(session, target, damage, *, critical_hit=False, critical_strike=False):
    if damage <= 0 or not is_unknown(session, target):
        return damage
    if critical_hit:
        return math.ceil(damage * 1.7)
    if critical_strike:
        return math.ceil(damage * 1.5)
    return damage


def resist_fraction(session, target, fraction):
    """Only Blader/Bit Beast defense reduction is resisted."""
    return fraction * .5 if is_unknown(session, target) else fraction


def shred_stats(session, target, stats, fraction):
    """Keep the full skill-shredded value for an exclusive Critical Hit."""
    from .fallen_empire_rules import imperial_armor
    if imperial_armor(session, target):
        return dict(stats)
    result = dict(stats)
    current = float(stats.get("defense", 0))
    full = float(stats.get("_unknown_full_defense", current))
    if is_unknown(session, target):
        result["_unknown_full_defense"] = max(0., full * (1 - fraction))
    result["defense"] = max(0., current * (1 - resist_fraction(session, target, fraction)))
    return result


def bypass_resistance(session, target, stats):
    if not is_unknown(session, target) or "_unknown_full_defense" not in stats:
        return stats
    out = dict(stats)
    out["defense"] = out.pop("_unknown_full_defense")
    return out


def with_full_skill_debuffs(session, key, stats):
    """Carry the unresisted amount of active DSL Avatar stat debuffs."""
    if not is_unknown(session, key):
        return stats
    extra = sum(b.get("unknown_extra_def_loss", 0)
                for b in getattr(session.status, "active_buffs", {}).get(key, [])
                if b.get("stat") == "defense")
    if not extra:
        return stats
    return dict(stats, _unknown_full_defense=max(0., stats.get("defense", 0) - extra))


def arm_stamina_lock(session, key, target):
    if not is_unknown(session, key):
        return
    locks = getattr(session, "_unknown_stamina_heal_until", None)
    if locks is None:
        locks = session._unknown_stamina_heal_until = {}
    # The cast's round counts: Stamina heals after both moves; the next
    # two rounds remain blocked. Recasting refreshes rather than stacks.
    locks[target] = max(locks.get(target, 0), session.round + 2)


def defense_break_until(session, key):
    if not faces_unknown(session, key):
        return 0
    return getattr(session, "_unknown_defense_break_until", {}).get(key, 0)


def defense_break_factor(session, key):
    return (DEFENSE_BREAK_FACTOR if 0 < getattr(session, "round", 1)
            <= defense_break_until(session, key) else 1.0)


def special_cast(session, key, target, logs):
    if not is_unknown(session, key):
        return
    session.ability._heal(key, 299, logs, "Abyssal Restoration")
    arm_stamina_lock(session, key, target)
    if faces_unknown(session, target):
        breaks = getattr(session, "_unknown_defense_break_until", None)
        if breaks is None:
            breaks = session._unknown_defense_break_until = {}
        # Damage stats for the current exchange are already snapshotted.
        # The next three rounds are affected; another Special refreshes.
        breaks[target] = max(breaks.get(target, 0), session.round + DEFENSE_BREAK_TURNS)
        logs.append("🌑 **Abyssal Restoration** — enemy DEF broken by 50% for the next 3 turns!")
    logs.append("🌑 **Abyssal Restoration** — enemy Stamina HP healing blocked for 3 turns!")


def faces_unknown(session, key):
    blades = getattr(session, "blades", {}) or {}
    return key in blades and not is_unknown_blade(blades[key]) and any(
        other != key and is_unknown_blade(blade) for other, blade in blades.items())


def healing_locked(session, key):
    """Unknown's opponent cannot restore HP from turn 11 of either phase."""
    return (getattr(session, "round", 1) > HEAL_LOCK_AFTER_TURN
            and faces_unknown(session, key))


def stamina_heal_blocked(session, key):
    return (healing_locked(session, key) or
            getattr(session, "_unknown_stamina_heal_until", {}).get(key, -1)
            >= getattr(session, "round", 1))


def stamina_heal_block_reason(session, key):
    if healing_locked(session, key):
        return HEAL_LOCK_NAME
    if stamina_heal_blocked(session, key):
        return "Unknown's Abyssal Restoration"
    return None


def siphon_values(turn, own, enemy, cap):
    """Shared normal-battle/AI stamina arithmetic; no resurrection or overfill."""
    if turn <= 0 or turn % SIPHON_INTERVAL or own <= 0 or enemy <= 0:
        return own, enemy, 0.0, 0.0
    stolen = min(SIPHON_STAMINA, enemy)
    # A full stamina bar does not protect the opponent from the drain.
    recovered = min(stolen, max(0.0, cap - own))
    return round(own + recovered, 2), round(enemy - stolen, 2), stolen, recovered


def end_round_siphon(session, key, target, logs):
    """Steal after ordinary recovery/attrition, before the stamina KO check."""
    if not is_unknown(session, key) or not faces_unknown(session, target):
        return
    turn = session.round
    if turn <= 0 or turn % SIPHON_INTERVAL or session.finished:
        return
    if session.hp.get(key, 0) <= 0 or session.hp.get(target, 0) <= 0:
        return
    applied = getattr(session, "_unknown_siphon_turn", None)
    if applied == turn:
        return
    session._unknown_siphon_turn = turn
    sm = session.stamina_manager
    own, enemy, stolen, recovered = siphon_values(
        turn, sm.stamina[key], sm.stamina[target], sm.cap_for(key))
    if stolen <= 0:
        return
    sm.stamina[key], sm.stamina[target] = own, enemy
    logs.append(f"🌑 **{SIPHON_NAME}** — stole **{stolen:g} STA** and recovered **{recovered:g} STA**!")
