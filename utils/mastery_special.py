"""Profile-scoped mastery Special unlocks; never mutate the public registry."""
from copy import deepcopy


def _is_astral(blade):
    return bool(blade and blade.get("id") == "BB169" and blade.get("name") == "Galactic Astral")


def unlocked(profile, blade):
    if not _is_astral(blade) or not blade.get("mastery_special"):
        return False
    from cogs.extras.mastery import MAX_MASTERY_LEVEL, get_entry, level_from_xp
    try:
        return level_from_xp(int(get_entry(profile or {}, blade["name"]).get("xp", 0))) == MAX_MASTERY_LEVEL
    except (TypeError, ValueError, AttributeError):
        return False


def resolve(profile, blade):
    """Replace the equipped move on a detached owner-specific battle/preview."""
    if not unlocked(profile, blade):
        return blade
    return _with_special(blade)


def for_abyssal_trial(blade):
    """Encounter-only override; player unlocks still require mastery."""
    if not _is_astral(blade) or not blade.get("mastery_special"):
        return blade
    return _with_special(blade)


def _with_special(blade):
    out = deepcopy(blade)
    out["special_move"] = deepcopy(out["mastery_special"])
    return out


def true_hits(blade):
    """Only the unlocked signature can supply the two fixed terminal hits."""
    if not _is_astral(blade):
        return ()
    special = blade.get("special_move") or {}
    if special.get("name") != "Galactic Meteor Shower":
        return ()
    return (int(special["true_damage_per_hit"]),) * int(special["hits"])


def private_description(profile, blade):
    if not unlocked(profile, blade):
        return None
    move = blade["mastery_special"]
    return f"☄️ **{move['name']}** — Mastery 10 unlocked!\n{move['description']}"
