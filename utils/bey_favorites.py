"""Owner-scoped favorite stars and exact-instance automatic sale selection.

All writes/sale settlement run inside mutate_user. A confirmation carries
physical IDs, never a name/count that might select another copy after a trade.
"""
from collections import Counter

KEY = "favorite_bey_ids"
SALE_REVISION = "inventory_sale_revision"


def bump_sale_revision(profile):
    profile[SALE_REVISION] = int(profile.get(SALE_REVISION, 0) or 0) + 1


def favorite_ids(profile):
    ids = profile.get(KEY)
    return {str(i) for i in ids if isinstance(i, str)} if isinstance(ids, list) else set()


def prune_favorites(profile, entries):
    if KEY in profile:
        profile[KEY] = sorted(favorite_ids(profile) & {e["instance_id"] for e in entries})


def set_favorite(profile, instance_id, enabled):
    from .bey_components import EquipmentError, reconcile
    reconcile(profile)
    if not any(e["instance_id"] == instance_id for e in profile["bey_instances"]):
        raise EquipmentError("That Bey copy is no longer in your inventory.")
    ids = favorite_ids(profile)
    if enabled:
        ids.add(instance_id)
    else:
        ids.discard(instance_id)
    profile[KEY] = sorted(ids)


def protected_sale_ids(profile):
    """Never sell favorites, equipped deck instances, Corruption or wagered Beys."""
    from .bey_deck import equipped_instance_ids
    from .corruption_progress import KEY as CORRUPTION_KEY, risk_instance
    protected = favorite_ids(profile) | set(equipped_instance_ids(profile))
    protected.update(profile.get(CORRUPTION_KEY) or {})
    if locked := risk_instance(profile):
        protected.add(locked)
    if active := profile.get("active_bey_instance"):
        protected.add(active)
    return protected


def _key(entry):
    return str(entry["name"]).casefold().strip()


def duplicate_candidates(profile):
    """Keep at least one of each species, and every protected physical copy."""
    from .bey_components import reconcile
    reconcile(profile)
    entries = profile["bey_instances"]
    protected = protected_sale_ids(profile)
    kept = {_key(e) for e in entries if e["instance_id"] in protected}
    result = []
    for entry in entries:
        key = _key(entry)
        if entry["instance_id"] in protected:
            continue
        if key not in kept:
            kept.add(key)
        else:
            result.append(entry)
    return result


def remove_auto_sale_ids(profile, requested_ids, *, keep_one=True):
    """Remove only confirmed, currently eligible copies. Keep one by default.

    Return actual removed entries for settlement. Components remain in inventory,
    matching the existing duplicate-sale behavior. Reconciliation never has to
    guess which same-name physical ID was removed.
    """
    from .bey_components import reconcile
    reconcile(profile)
    eligible = set(requested_ids) - protected_sale_ids(profile)
    counts = Counter(_key(e) for e in profile["bey_instances"])
    inventory, entries, removed = [], [], []
    for item, entry in zip(profile["inventory"], profile["bey_instances"]):
        key = _key(entry)
        if entry["instance_id"] in eligible and (not keep_one or counts[key] > 1):
            counts[key] -= 1
            removed.append(entry)
        else:
            inventory.append(item)
            entries.append(entry)
    profile["inventory"] = inventory
    profile["bey_instances"] = entries
    reconcile(profile)
    return removed


def settle_auto_sale(profile, prices_by_id, *, keep_one=True):
    """Atomically pay only approved physical copies actually removed."""
    removed = remove_auto_sale_ids(profile, prices_by_id, keep_one=keep_one)
    earned = sum(prices_by_id[e["instance_id"]] for e in removed)
    profile["coins"] = profile.get("coins", 0) + earned
    if removed:
        bump_sale_revision(profile)
    return removed, earned, profile["coins"]
