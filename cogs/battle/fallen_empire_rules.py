"""Encounter-specific Imperial Armor. No effect on collectible Azeroth Beys."""


def _vessel_armor(session, key):
    controller = getattr(session, "npc_controller", None)
    blade = (getattr(session, "blades", None) or {}).get(key) or {}
    return bool(controller is not None and str(getattr(controller, "key", "")) == str(key)
                and blade.get("id") == "BB041" and blade.get("story_azeroth_vessel")
                and not blade.get("custom"))


def imperial_armor(session, key):
    from .unknown_org import active
    return _vessel_armor(session, key) or active(session, key)

def blocks_defense_debuff(session, key, stat):
    return stat in ("defense", "defence") and imperial_armor(session, key)


def corruption_blocked(session):
    """The Fallen Empire vessel encounter prohibits Corruption for both sides."""
    return any(_vessel_armor(session, key) for key in (getattr(session, "blades", None) or {}))
