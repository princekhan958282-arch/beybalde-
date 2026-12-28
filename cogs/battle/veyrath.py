"""Battle-local secret Blader effects, scoped to authored Veyrath."""
from . import azeroth

BLADER_ID = "avatar_veyrath"
PERMANENT = 10**9


def is_blader(card):
    return (card or {}).get("id") == BLADER_ID


def paired(session, key, card=None):
    if card is None:
        card = (getattr(session, "avatar_cards", None) or {}).get(key)
    return is_blader(card) and azeroth.is_veyrath_bey(session, key)


def effect(session, key, name):
    card = (getattr(session, "avatar_cards", None) or {}).get(key)
    if not is_blader(card):
        return None
    manager = getattr(session, "skills_manager", None) or getattr(session, "original_generation", None)
    if not manager or not hasattr(manager, "effect"):
        return None
    value = manager.effect(key, name)
    return value if isinstance(value, dict) else None


def crit_bonus(session, key):
    return float((effect(session, key, "veyrath_raven_omen") or {}).get("chance", 0))


def true_fraction(session, key, move):
    if move != "attack":
        return 0.0
    return float((effect(session, key, "veyrath_fallen_emperor") or {}).get("fraction", 0))


def activate(manager, key, other, raw):
    session = manager.s
    if not is_blader((getattr(session, "avatar_cards", None) or {}).get(key)):
        return
    kind = raw.get("effect_type")
    if kind == "veyrath_raven_omen":
        bonus = float(raw.get("crit_bonus", .30))
        manager.put(key, "veyrath_raven_omen", PERMANENT, chance=bonus)
        gimmicks = getattr(session, "type_gimmicks", None)
        if gimmicks:
            # Same-source refresh; activating again cannot stack the percentage.
            gimmicks.critical_strike_grants[key] = bonus
        sm = getattr(session, "stamina_manager", None)
        if sm:
            gauge = max(0, sm.gauge.get(other, 0))
            sm.gauge[other] = max(0, gauge - int(gauge * float(raw.get("gauge_drain_pct", .60))))
    elif kind == "veyrath_knight_dominion" and paired(session, key):
        manager.put(key, "veyrath_knight_dominion", PERMANENT,
                    cap=int(raw.get("stack_cap", 30)),
                    defense_pierce_pct=float(raw.get("defense_pierce_pct", .45)))
        azeroth.grant_conquest(session, key, other, int(raw.get("stacks", 10)), source="blader")
    elif kind == "veyrath_fallen_emperor":
        manager.put(key, "veyrath_fallen_emperor", PERMANENT, fraction=float(raw.get("true_fraction", .50)))
