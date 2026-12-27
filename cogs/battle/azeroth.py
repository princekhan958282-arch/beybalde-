"""Azeroth's battle-only pairing. Public card data keeps standard skill costs."""
BEAST_ID = "avatar_bb_azeroth"
BEY_ID = "BB041"
CONQUEST_NAME = "Imperial Conquest"
CONQUEST_COUNTER = CONQUEST_NAME + "_stacks"


def is_beast(card):
    return (card or {}).get("id") == BEAST_ID


def paired(session, key, card=None):
    blade = (getattr(session, "blades", None) or {}).get(key) or {}
    if card is None:
        card = (getattr(session, "bit_beast_cards", None) or {}).get(key) or (
            getattr(session, "avatar_cards", None) or {}).get(key) or {}
    return is_beast(card) and blade.get("id") == BEY_ID and not blade.get("custom")


def grant_conquest(session, key, other, count):
    """Grant the same counter and buffs as real Attack wins, never a second counter."""
    if not paired(session, key):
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
