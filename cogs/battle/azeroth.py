"""Azeroth's battle-only pairing. Public card data keeps standard skill costs."""
BEAST_ID = "avatar_bb_azeroth"
BEY_ID = "BB041"
CONQUEST_NAME = "Imperial Conquest"
CONQUEST_COUNTER = CONQUEST_NAME + "_stacks"
CONQUEST_DUAL_CRIT_PER_STACK = .06


def is_beast(card):
    return (card or {}).get("id") == BEAST_ID


def is_veyrath_bey(session, key):
    blade = (getattr(session, "blades", None) or {}).get(key) or {}
    return blade.get("id") == BEY_ID and not blade.get("custom")


KNIGHT_AUTHORITY = "Knight Authority"
MAX_PIERCE = .95


def defense_pierce(session, key, target, *, critical_hit=False, special=False):
    """Actual DEF penetration for the genuine set, additive and capped.

    Knight Authority's authored 50% owns the first part; Knight Dominion's
    permanent skill adds 45 points. This is not a persistent enemy stat debuff.
    Imperial Armor retains its ordinary-Attack reduction immunity, and
    Unknown still resists the Blader portion except on exclusive crits.
    """
    if not is_veyrath_bey(session, key):
        return 0.0
    from . import veyrath, unknown_rules
    from .fallen_empire_rules import imperial_armor
    if imperial_armor(session, target) and not special:
        return 0.0
    blade = session.blades[key]
    engine = getattr(session, "ability", None)
    status = getattr(session, "status", None)
    silenced = callable(getattr(status, "is_silenced", None)) and status.is_silenced(key)
    disabled = bool(getattr(engine, "ability_2_disabled", {}).get(key))
    base = 0.0
    if not silenced and not disabled:
        base = next((float(ab.get("ignore_def_pct", 0)) for ab in blade.get("abilities", [])
                     if ab.get("name") == KNIGHT_AUTHORITY), 0.0)
    dominion = veyrath.effect(session, key, "veyrath_knight_dominion") or {}
    extra = 0.0 if imperial_armor(session, key) else float(dominion.get("defense_pierce_pct", 0))
    if not critical_hit:
        extra = unknown_rules.resist_fraction(session, target, extra)
    return max(0.0, min(MAX_PIERCE, base + extra))


def pierce_stats(stats, fraction):
    """Only adjust the hit calculation; keep full DEF for ordinary counters."""
    if fraction <= 0 or stats.get("_ignore_defense", False):
        return stats
    out = dict(stats)
    before = float(stats.get("defense", 50))
    out["_counter_defense"] = before
    out["defense"] = max(1.0, before * (1.0 - fraction))
    return out


def conquest_crit_bonus(session, key):
    """Hidden dedicated crit chance from the live, shared Conquest counter."""
    if not is_veyrath_bey(session, key):
        return 0.0
    status = getattr(session, "status", None)
    if callable(getattr(status, "is_silenced", None)) and status.is_silenced(key):
        return 0.0
    counters = getattr(getattr(session, "ability", None), "counters", {})
    count = max(0, int(counters.get((key, CONQUEST_COUNTER), 0)))
    return min(1.0, count * CONQUEST_DUAL_CRIT_PER_STACK)


def conquest_limit(session, key, counter, default):
    if counter != CONQUEST_COUNTER or not is_veyrath_bey(session, key):
        return default
    from .fallen_empire_rules import imperial_armor
    if imperial_armor(session, key):
        return min(default, 10)
    from . import veyrath
    dominion = veyrath.effect(session, key, "veyrath_knight_dominion")
    return max(default, int(dominion["cap"])) if dominion else default


def paired(session, key, card=None):
    if card is None:
        card = (getattr(session, "bit_beast_cards", None) or {}).get(key) or (
            getattr(session, "avatar_cards", None) or {}).get(key) or {}
    return is_beast(card) and is_veyrath_bey(session, key)


def grant_conquest(session, key, other, count, *, source="beast"):
    """Grant the same counter and buffs as real Attack wins, never a second counter."""
    if source == "blader":
        from . import veyrath
        if not veyrath.paired(session, key):
            return
    elif not paired(session, key):
        return
    engine = getattr(session, "ability", None)
    if engine is None or not hasattr(engine, "_rules_for"):
        return
    for _, rule in engine._rules_for(session.blades[key], key):
        if rule.get("_name") != CONQUEST_NAME or rule.get("when") != "on_attack_win":
            continue
        for op in rule.get("do", []):
            if op.get("op") == "stacking_buff":
                # The hidden pairing is not announced on the shared battle log.
                for _ in range(count):
                    engine._run_ops({"do": [op]}, CONQUEST_NAME, key, other,
                                    "attack", 0, 0, [], "win")
                return
