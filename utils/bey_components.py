"""Physical Disk/Driver ownership in additive profile JSON fields.

Inventory/progression stay in their legacy format. Only this module creates
component instances; reconciliation is idempotent under database's profile lock.
"""
from __future__ import annotations

import copy
from collections import Counter, defaultdict, deque
from uuid import uuid4

from .character_registry import CORE_STATS, REGISTRY


class EquipmentError(ValueError):
    pass


def _name(item):
    return str(item.get("name", "")) if isinstance(item, dict) else str(item)


def compatible(part: dict, blade: dict) -> bool:
    rules = part["compatibility"]
    for field, blade_field in (("bey_ids", "id"), ("types", "type"), ("generations", "generation")):
        allowed = rules.get(field)
        if allowed and str(blade.get(blade_field)).casefold() not in {str(x).casefold() for x in allowed}:
            return False
    return str(blade.get("id")) not in rules.get("excluded_bey_ids", [])


def _grant(profile, definition):
    item = {"instance_id": uuid4().hex, "definition_id": definition["id"]}
    profile.setdefault("part_instances", []).append(item)
    return item["instance_id"]


def _ledger(profile):
    result = {}
    for item in profile.get("part_instances", []):
        ident = item["instance_id"]
        if ident in result or not REGISTRY.part(item["definition_id"]):
            raise EquipmentError("Duplicate or unknown physical part record.")
        result[ident] = item
    return result


def definition_for(profile, ident):
    item = _ledger(profile).get(ident)
    return REGISTRY.part(item["definition_id"]) if item else None


def _migrate_jail_jormungand(profile: dict) -> None:
    """Keep name-keyed ownership/progression attached to the unchanged BB155."""
    blade = REGISTRY.find_bey("BB155")
    if not blade or blade["name"] != "Jail Jormungand":
        return
    canonical = blade["name"]
    old_names = {name.casefold() for name in blade.get("aliases", [])}

    def renamed(value):
        return canonical if isinstance(value, str) and value.casefold() in old_names else value

    for item in profile.get("inventory", []):
        if isinstance(item, dict):
            item["name"] = renamed(item.get("name"))
    if isinstance(profile.get("inventory"), list):
        profile["inventory"] = [renamed(item) for item in profile["inventory"]]
    for item in profile.get("bey_instances", []):
        item["name"] = renamed(item.get("name"))
    if "active_beyblade" in profile:
        profile["active_beyblade"] = renamed(profile["active_beyblade"])
    for field in ("bey_progress", "spin_mode"):
        bucket = profile.get(field)
        if not isinstance(bucket, dict):
            continue
        for key in list(bucket):
            if renamed(key) == key:
                continue
            old = bucket.pop(key)
            if canonical not in bucket:
                bucket[canonical] = old
            elif field == "bey_progress":
                # Retain both records when a player already has both spellings.
                profile.setdefault("bey_rename_archive", {}).setdefault(key, copy.deepcopy(old))
                current = bucket[canonical]
                if old.get("xp", 0) > current.get("xp", 0):
                    profile["bey_rename_archive"].setdefault(canonical, copy.deepcopy(current))
                    bucket[canonical] = old


def reconcile(profile: dict) -> None:
    """Grant each copy's defaults once and adapt legacy purchased equipment.

    Generic inventory consumption releases components to available inventory.
    Trades/listings instead explicitly move the copy and attached components.
    A components_granted marker survives transfers so defaults cannot respawn.
    """
    _migrate_jail_jormungand(profile)
    inventory = profile.get("inventory")
    if not isinstance(inventory, list):
        return
    names = [_name(n) for n in inventory]
    old = profile.get("bey_instances") or []
    remove = Counter(e["name"] for e in old) - Counter(names)
    # Generic name-only duplicate consumption must not accidentally delete
    # the exact fused copy or the one currently wagered against Unknown.
    from .corruption_progress import KEY as CORRUPTION_KEY, risk_instance
    locked = risk_instance(profile)
    from .bey_favorites import favorite_ids, prune_favorites
    protected = set(profile.get(CORRUPTION_KEY) or {}) | favorite_ids(profile)
    if locked:
        protected.add(locked)
    removed_ids = set()
    for entry in sorted(old, key=lambda e: e["instance_id"] in protected):
        if remove[entry["name"]] > 0:
            remove[entry["name"]] -= 1
            removed_ids.add(entry["instance_id"])
    if locked and (locked in removed_ids or not any(e["instance_id"] == locked for e in old)):
        raise EquipmentError("The Bey wagered against Unknown cannot be sold, traded or consumed until the attempt ends.")
    buckets = defaultdict(deque)
    for entry in old:
        if entry["instance_id"] not in removed_ids:
            buckets[entry["name"]].append(entry)
    entries = []
    for name in names:
        entries.append(buckets[name].popleft() if buckets[name] else {
            "instance_id": uuid4().hex, "name": name, "parts": {}})
    profile["bey_instances"] = entries
    prune_favorites(profile, entries)
    active_name = str(profile.get("active_beyblade") or "")
    selected = next((e for e in entries if e["instance_id"] == profile.get("active_bey_instance")
                     and e["name"] == active_name), None)
    if selected is None:
        selected = next((e for e in entries if e["name"] == active_name), None)
    profile["active_bey_instance"] = selected["instance_id"] if selected else None
    legacy = profile.get("component_equipment_version", 0) < 2
    profile.setdefault("part_instances", [])
    ledger = _ledger(profile)
    # Names remain the ownership API for legacy shop parts/custom Beys only.
    owned = {str(n).casefold() for n in profile.get("parts", [])}
    for name in profile.get("parts", []):
        part = REGISTRY.part(name)
        if part and part.get("source") != "beyblade_default" and not any(
            i["definition_id"] == part["id"] for i in ledger.values()
        ):
            ident = _grant(profile, part)
            ledger[ident] = profile["part_instances"][-1]
    sold = {ident for ident, item in ledger.items() if
            REGISTRY.part(item["definition_id"]).get("source") != "beyblade_default"
            and REGISTRY.part(item["definition_id"])["name"].casefold() not in owned}
    profile["part_instances"] = [i for i in profile["part_instances"] if i["instance_id"] not in sold]
    for ident in sold:
        del ledger[ident]
    seen = set()
    for entry in entries:
        blade = REGISTRY.find_bey(entry["name"])
        if not blade:
            continue
        refs = entry.setdefault("parts", {})
        previous = dict(refs)
        if not entry.get("components_granted"):
            bundled = {}
            for slot in ("disk", "driver"):
                ident = _grant(profile, REGISTRY.part(blade["default_parts"][slot]))
                ledger[ident] = profile["part_instances"][-1]
                bundled[slot] = ident
            entry["bundled_parts"] = bundled
            entry["components_granted"] = True
            refs.update(bundled)
            if legacy:
                choices = list(previous.values())
                if not profile.get("component_equipment_version") and entry is selected:
                    choices += profile.get("equipped_parts", [])
                for value in choices:
                    part = REGISTRY.part(value)
                    if part and part["name"].casefold() in owned and compatible(part, blade):
                        ident = next((i for i, item in ledger.items() if item["definition_id"] == part["id"] and i not in seen), None)
                        if ident:
                            refs[part["category"]] = ident
        for slot in ("disk", "driver"):
            ident = refs.get(slot)
            part = REGISTRY.part(ledger[ident]["definition_id"]) if ident in ledger else None
            if ident in seen or not part or part["category"] != slot or not compatible(part, blade):
                # A sold purchased part returns the available bundled stock.
                fallback = entry.get("bundled_parts", {}).get(slot)
                if fallback in ledger and fallback not in seen and compatible(REGISTRY.part(ledger[fallback]["definition_id"]), blade):
                    refs[slot] = ident = fallback
                else:
                    raise EquipmentError(f"Invalid or multiply equipped {slot} on {entry['instance_id']}")
            seen.add(ident)
    profile["component_equipment_version"] = 2
    if REGISTRY.find_bey(active_name):
        rings = [name for name in profile.get("equipped_parts", []) if not REGISTRY.part(name)]
        profile["equipped_parts"] = rings + [REGISTRY.part(ledger[i]["definition_id"])["name"]
                                            for i in (selected["parts"].values() if selected else [])]
    from .bey_deck import reconcile_deck
    reconcile_deck(profile)


def active_instance(profile: dict, blade: dict):
    if not REGISTRY.find_bey(blade.get("id") or blade.get("name", "")):
        return None
    records = profile.get("bey_instances") or []
    name = blade.get("name")
    return next((e for e in records if e["name"] == name and
                 e["instance_id"] == profile.get("active_bey_instance")), None) or \
        next((e for e in records if e["name"] == name), None)


def select_instance(profile: dict, instance_id: str) -> dict:
    reconcile(profile)
    entry = next((e for e in profile["bey_instances"] if e["instance_id"] == instance_id), None)
    if entry is None:
        raise EquipmentError("That Bey copy is no longer in your inventory.")
    profile["active_beyblade"] = entry["name"]
    profile["active_bey_instance"] = entry["instance_id"]
    profile["active_copy"] = None
    profile["active_custom_bey"] = entry["name"] == (profile.get("custom_bey") or {}).get("name")
    from .bey_deck import sync_slot1_from_legacy
    sync_slot1_from_legacy(profile)
    reconcile(profile)
    return entry


def owned_parts(profile, *, reconciled=False):
    """Physical item IDs for UI/commands; equipped state derives from slots."""
    if not reconciled:
        reconcile(profile)
    equipped = {i: e["instance_id"] for e in profile["bey_instances"] for i in e["parts"].values()}
    return [dict(REGISTRY.part(i["definition_id"]), instance_id=i["instance_id"],
                 equipped_on=equipped.get(i["instance_id"])) for i in profile["part_instances"]]


def equip(profile: dict, part_name: str, *, remove: bool = False) -> dict:
    reconcile(profile)
    blade = REGISTRY.find_bey(profile.get("active_beyblade", ""))
    entry = active_instance(profile, blade or {})
    if profile.get("active_copy") or not blade or not entry:
        raise EquipmentError("Equip an owned official Bey copy first.")
    ledger = _ledger(profile)
    part = definition_for(profile, part_name) or REGISTRY.part(part_name)
    if not part:
        raise EquipmentError("Unknown Disk or Driver.")
    slot = part["category"]
    previous = entry["parts"][slot]
    if remove:
        if definition_for(profile, previous)["id"] != part["id"] or (part_name in ledger and previous != part_name):
            raise EquipmentError("That part is not equipped on this Bey copy.")
        candidate = entry.get("bundled_parts", {}).get(slot)
        if candidate == previous:
            raise EquipmentError("A Bey must always have a Disk and Driver. Select a replacement.")
        ident = candidate
    elif part_name in ledger:
        ident = part_name
    else:
        matches = [i for i, item in ledger.items() if item["definition_id"] == part["id"]]
        used = {i for e in profile["bey_instances"] for i in e["parts"].values()}
        ident = previous if previous in matches else next((i for i in matches if i not in used), matches[0] if matches else None)
    if ident not in ledger:
        raise EquipmentError("You do not own an available replacement part.")
    replacement = definition_for(profile, ident)
    if not compatible(replacement, blade):
        raise EquipmentError("This part is incompatible with the equipped Main Frame.")
    donor = next((e for e in profile["bey_instances"]
                  if e is not entry and ident in e["parts"].values()), None)
    previous_part = definition_for(profile, previous)
    if donor:
        if remove:
            raise EquipmentError("Your stock part is equipped on another Bey copy. Equip a replacement or swap it back first.")
        donor_blade = REGISTRY.find_bey(donor["name"])
        if (not donor_blade or donor["parts"].get(slot) != ident
                or not compatible(previous_part, donor_blade)):
            raise EquipmentError("Cannot swap: your current part is incompatible with the other Bey's Main Frame.")
        donor["parts"][slot] = previous
    entry["parts"][slot] = ident
    reconcile(profile)
    return {"part": replacement["name"], "previous": previous, "part_instance_id": ident,
            "instance_id": entry["instance_id"], "previous_part": previous_part["name"],
            "unchanged": previous == ident,
            "swapped_with": donor["name"] if donor else None,
            "swapped_instance_id": donor["instance_id"] if donor else None}


def _mounted_parts(profile: dict, blade: dict, entry):
    # Build the physical ledger once, not once per slot and once again for
    # the card's display names. Large bags may own 4,000+ components.
    ledger = _ledger(profile) if entry else {}
    parts = {}
    for slot in ("disk", "driver"):
        record = ledger.get(entry["parts"][slot]) if entry else None
        part = REGISTRY.part(record["definition_id"]) if record else (
            None if entry else REGISTRY.part(blade["default_parts"][slot]))
        if not part or part["category"] != slot or not compatible(part, blade):
            raise EquipmentError(f"Invalid {slot} reference")
        parts[slot] = part
    return parts


def _mounted_stats(parts):
    stats = dict.fromkeys(CORE_STATS, 0)
    for part in parts.values():
        for stat in CORE_STATS:
            stats[stat] += part["stats"][stat]
    return stats


def part_stats(profile: dict, blade: dict) -> dict:
    return _mounted_stats(_mounted_parts(profile, blade, active_instance(profile, blade)))


def assemble(profile: dict, blade: dict) -> tuple[dict, dict]:
    """Fresh frame+disk+driver; never add to a previous assembled statline."""
    if profile.get("component_equipment_version") != 2:
        profile = copy.deepcopy(profile)
        reconcile(profile)
    entry = active_instance(profile, blade)
    mounted = _mounted_parts(profile, blade, entry)
    contribution = _mounted_stats(mounted)
    canonical = REGISTRY.find_bey(blade.get("id") or blade["name"])
    # Mounted spin/form changes remain frame modifiers, preserving stock forms.
    frame = {s: blade["main_frame"][s] + blade["stats"][s] - canonical["stats"][s] for s in CORE_STATS}
    from cogs.economy.shop import get_part_stat_deltas
    rings = [name for name in profile.get("equipped_parts", []) if not REGISTRY.part(name)]
    modifiers = get_part_stat_deltas(rings)
    result = copy.deepcopy(blade)
    delta = {}
    for stat in CORE_STATS:
        frame[stat] += modifiers.get(stat, 0)
        result["stats"][stat] = frame[stat] + contribution[stat]
        # Existing level engines use full stock totals: return only replacement
        # delta (rings are applied separately by the shared loadout adapter).
        stock = sum(REGISTRY.part(blade["default_parts"][slot])["stats"][stat] for slot in ("disk", "driver"))
        delta[stat] = contribution[stat] - stock
    result["component_snapshot"] = {"instance_id": entry["instance_id"] if entry else None,
        "main_frame": frame, "parts": copy.deepcopy(entry["parts"] if entry else blade["default_parts"]),
        "part_stats": contribution, "legacy_frame_modifiers": modifiers,
        "part_names": {slot: part["name"] for slot, part in mounted.items()}}
    return result, delta


def detach_bey(profile, name, *, prefer_unequipped: bool = False):
    """Remove named or instance-matching copy into escrow with its attached components.

    Available components remain with the sender; purchased parts move their
    legacy ownership name too. Caller must save/transfer the returned bundle.
    """
    reconcile(profile)
    from .bey_deck import equipped_instance_ids, reconcile_deck
    equipped_ids = equipped_instance_ids(profile)
    from .corruption_progress import risk_instance
    locked = risk_instance(profile)
    # Match by exact instance_id first if supplied, otherwise match by species name.
    index = next((i for i, e in enumerate(profile.get("bey_instances", []))
                  if e.get("instance_id") == name), None)
    if index is None:
        # Preserve copies pinned in Rival Deck Slots 2–3 (or all deck slots when
        # selling spares); Slot 1 (index 0) remains the default match otherwise.
        protected_slots = (1, 2, 3) if prefer_unequipped else (2, 3)
        matching = [i for i, item in enumerate(profile.get("inventory", []))
                    if _name(item).casefold() == str(name).casefold()]
        matches = [i for i in matching if profile["bey_instances"][i]["instance_id"] != locked]
        if matching and not matches:
            raise EquipmentError("The Bey wagered against Unknown cannot be traded or sold.")
        index = next(
            (i for i in matches
             if i < len(profile.get("bey_instances", []))
             and equipped_ids.get(profile["bey_instances"][i].get("instance_id")) not in protected_slots),
            matches[0] if matches else None,
        )
    if index is None:
        raise EquipmentError("That Bey is no longer owned.")
    if profile["bey_instances"][index]["instance_id"] == locked:
        raise EquipmentError("The Bey wagered against Unknown cannot be traded or sold.")
    item = profile["inventory"].pop(index)
    entry = profile["bey_instances"].pop(index)
    attached = set(entry.get("parts", {}).values())
    components = [i for i in profile.get("part_instances", []) if i["instance_id"] in attached]
    profile["part_instances"] = [i for i in profile.get("part_instances", []) if i["instance_id"] not in attached]

    # Clean up profile["parts"] safely with case-insensitive matching
    for component in components:
        part = REGISTRY.part(component["definition_id"])
        if part and part.get("source") != "beyblade_default":
            target_case = str(part["name"]).casefold()
            for p_idx, p_name in enumerate(profile.get("parts", [])):
                if str(p_name).casefold() == target_case:
                    profile["parts"].pop(p_idx)
                    break

    # Clean up profile["equipped_parts"] for detached parts
    for component in components:
        part = REGISTRY.part(component["definition_id"])
        if part:
            p_case = str(part["name"]).casefold()
            profile["equipped_parts"] = [
                ep for ep in profile.get("equipped_parts", [])
                if str(ep).casefold() != p_case
            ]

    if profile.get("active_bey_instance") == entry.get("instance_id"):
        profile["active_beyblade"] = None
        profile["active_bey_instance"] = None
    deck = profile.get("equipped_deck")
    if isinstance(deck, list):
        for s_idx, slot in enumerate(deck):
            if isinstance(slot, dict) and slot.get("kind") == "instance" and slot.get("id") == entry.get("instance_id"):
                deck[s_idx] = None
    reconcile_deck(profile)
    reconcile(profile)
    return {"item": item, "bey_instance": entry, "part_instances": components}


def attach_bey(profile, bundle):
    """Restore escrow/receive trade without minting components. Atomic caller."""
    reconcile(profile)
    if {i["instance_id"] for i in bundle["part_instances"]} & _ledger(profile).keys():
        raise EquipmentError("Transferred component already exists.")
    if any(e["instance_id"] == bundle["bey_instance"]["instance_id"] for e in profile["bey_instances"]):
        raise EquipmentError("Transferred Bey already exists.")
    for item in bundle["part_instances"]:
        part = REGISTRY.part(item["definition_id"])
        if part.get("source") != "beyblade_default":
            if part["name"] in profile.get("parts", []):
                raise EquipmentError("Recipient already owns that purchased part; replace it before trading.")
            profile.setdefault("parts", []).append(part["name"])
    profile["inventory"].append(copy.deepcopy(bundle["item"]))
    profile["bey_instances"].append(copy.deepcopy(bundle["bey_instance"]))
    profile["part_instances"].extend(copy.deepcopy(bundle["part_instances"]))
    reconcile(profile)
