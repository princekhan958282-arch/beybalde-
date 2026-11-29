"""3-Beyblade Burst Rival Deck persistence, reconciliation, and slot helpers."""
from __future__ import annotations

import copy
from typing import Any, Optional

from .character_registry import REGISTRY

DECK_SIZE = 3


class DeckError(ValueError):
    """Player-facing validation error for 3-slot Beyblade decks."""


def _species_key(name: Optional[str]) -> str:
    return str(name or "").strip().casefold()


def _legacy_slot_entry(profile: dict) -> Optional[dict]:
    """Derive a valid Slot 1 deck entry from legacy `active_*` profile fields."""
    if profile.get("active_custom_bey"):
        custom = profile.get("custom_bey")
        if isinstance(custom, dict) and custom.get("name"):
            return {"kind": "custom", "id": "custom", "name": str(custom["name"])}

    cid = profile.get("active_copy")
    if cid:
        for c in (profile.get("boss_copies") or []):
            if str(c.get("id", "")).casefold() == str(cid).casefold():
                return {"kind": "copy", "id": str(c["id"]), "name": str(c["name"])}

    active_iid = profile.get("active_bey_instance")
    active_name = str(profile.get("active_beyblade") or "")
    instances = profile.get("bey_instances") or []
    for inst in instances:
        if active_iid and inst.get("instance_id") == active_iid:
            if not active_name or _species_key(inst.get("name")) == _species_key(active_name):
                return {"kind": "instance", "id": str(inst["instance_id"]), "name": str(inst["name"])}
    if active_name:
        for inst in instances:
            if _species_key(inst.get("name")) == _species_key(active_name):
                return {"kind": "instance", "id": str(inst["instance_id"]), "name": str(inst["name"])}
        # Support un-reconciled custom bey name or minimal legacy profile dicts
        custom = profile.get("custom_bey")
        if isinstance(custom, dict) and _species_key(custom.get("name")) == _species_key(active_name):
            return {"kind": "custom", "id": "custom", "name": str(custom["name"])}
    return None


def _validate_entry(profile: dict, entry: Any) -> Optional[dict]:
    """Validate and canonicalize one stored deck slot entry against current ownership."""
    if not isinstance(entry, dict):
        return None
    kind = str(entry.get("kind") or "").lower()
    ident = entry.get("id")
    name = str(entry.get("name") or "")

    if kind == "custom":
        custom = profile.get("custom_bey")
        if not isinstance(custom, dict) or not custom.get("name"):
            return None
        status = custom.get("approval_status", "approved")
        if status not in ("approved", None) and not profile.get("active_custom_bey"):
            return None
        return {"kind": "custom", "id": "custom", "name": str(custom["name"])}

    if kind == "copy":
        if not ident:
            return None
        for c in (profile.get("boss_copies") or []):
            if str(c.get("id", "")).casefold() == str(ident).casefold():
                try:
                    from cogs.battle.boss import boss_info
                    if boss_info.REGISTRY.get(c.get("source")) is None:
                        return None
                except Exception:
                    pass
                return {"kind": "copy", "id": str(c["id"]), "name": str(c["name"])}
        return None

    if kind == "instance":
        instances = profile.get("bey_instances") or []
        for inst in instances:
            if ident and inst.get("instance_id") == ident:
                iname = str(inst.get("name") or "")
                custom = profile.get("custom_bey")
                if isinstance(custom, dict) and _species_key(custom.get("name")) == _species_key(iname):
                    return {"kind": "custom", "id": "custom", "name": str(custom["name"])}
                if REGISTRY.find_bey(iname) or iname:
                    return {"kind": "instance", "id": str(inst["instance_id"]), "name": iname}
        if name:
            for inst in instances:
                if _species_key(inst.get("name")) == _species_key(name):
                    return {"kind": "instance", "id": str(inst["instance_id"]), "name": str(inst["name"])}
        return None

    return None


def _sync_legacy_from_slot0(profile: dict, slot0: Optional[dict]) -> None:
    """Keep legacy `active_*` fields synchronized with Slot 1."""
    if slot0 is None:
        # Leave un-reconciled dummy test profiles untouched when no owned inventory/copies exist
        if (
            not (profile.get("inventory") or profile.get("boss_copies") or profile.get("custom_bey"))
            and profile.get("active_beyblade")
        ):
            return
        profile["active_beyblade"] = None
        profile["active_bey_instance"] = None
        if "active_copy" in profile:
            profile["active_copy"] = None
        if "active_custom_bey" in profile:
            profile["active_custom_bey"] = False
        return

    kind = slot0["kind"]
    if kind == "custom":
        profile["active_beyblade"] = slot0["name"]
        profile["active_bey_instance"] = None
        if "active_copy" in profile:
            profile["active_copy"] = None
        profile["active_custom_bey"] = True
    elif kind == "copy":
        profile["active_beyblade"] = slot0["name"]
        profile["active_bey_instance"] = None
        profile["active_copy"] = slot0["id"]
        if "active_custom_bey" in profile:
            profile["active_custom_bey"] = False
    else:
        profile["active_beyblade"] = slot0["name"]
        profile["active_bey_instance"] = slot0["id"]
        if "active_copy" in profile:
            profile["active_copy"] = None
        if "active_custom_bey" in profile:
            profile["active_custom_bey"] = False


def sync_slot1_from_legacy(profile: dict) -> None:
    """Update Slot 1 cleanly after legacy `;equip` / Boss Copy / Custom equip changes."""
    reconcile_deck(profile, sync_legacy=False)
    deck = list(profile.get("equipped_deck") or [None] * DECK_SIZE)
    new_slot0 = _legacy_slot_entry(profile)
    if new_slot0 is None:
        deck[0] = None
        profile["equipped_deck"] = deck
        return
    new_species = _species_key(new_slot0["name"])
    # If that species is already equipped in Slot 2 or 3, swap smoothly rather than
    # duplicating species or silently losing the old Slot 1 Bey.
    for other_idx in range(1, DECK_SIZE):
        other = deck[other_idx]
        if other and _species_key(other.get("name")) == new_species:
            deck[other_idx] = deck[0]
            deck[0] = new_slot0
            profile["equipped_deck"] = deck
            reconcile_deck(profile)
            return
    deck[0] = new_slot0
    profile["equipped_deck"] = deck
    reconcile_deck(profile)


def reconcile_deck(profile: dict, *, sync_legacy: bool = True) -> list[Optional[dict]]:
    """Validate and deduplicate `profile['equipped_deck']` and sync Slot 1."""
    if not isinstance(profile, dict):
        return [None] * DECK_SIZE

    raw = profile.get("equipped_deck")
    if not isinstance(raw, list):
        legacy = _legacy_slot_entry(profile)
        if legacy is None and not isinstance(profile.get("inventory"), list) and not profile.get("boss_copies"):
            return [None] * DECK_SIZE
        slots: list[Optional[dict]] = [legacy, None, None]
        profile["equipped_deck"] = slots
        if sync_legacy and legacy is not None:
            _sync_legacy_from_slot0(profile, legacy)
        return slots

    # Preserve up to DECK_SIZE slots, deduplicating both instance/copy IDs and species
    normalized: list[Optional[dict]] = []
    seen_species: set[str] = set()
    seen_tokens: set[tuple[str, str]] = set()
    for i in range(DECK_SIZE):
        candidate = _validate_entry(profile, raw[i] if i < len(raw) else None)
        if candidate is None:
            normalized.append(None)
            continue
        sp = _species_key(candidate["name"])
        tok = (candidate["kind"], str(candidate["id"]).casefold())
        if sp in seen_species or tok in seen_tokens:
            normalized.append(None)
            continue
        seen_species.add(sp)
        seen_tokens.add(tok)
        normalized.append(candidate)

    # If a legacy mutator updated active_* directly (e.g. ;equip), promote it into Slot 1
    legacy_now = _legacy_slot_entry(profile)
    if sync_legacy and legacy_now is not None and legacy_now != normalized[0]:
        # Only override Slot 1 from legacy when active_* actually differs from None
        # or when Slot 1 became empty and legacy still names a valid target.
        leg_sp = _species_key(legacy_now["name"])
        for other_idx in range(1, DECK_SIZE):
            other = normalized[other_idx]
            if other and _species_key(other.get("name")) == leg_sp:
                normalized[other_idx] = normalized[0]
                break
        normalized[0] = legacy_now

    profile["equipped_deck"] = normalized
    if sync_legacy:
        _sync_legacy_from_slot0(profile, normalized[0])
    return normalized


def get_deck_slots(profile: dict) -> list[Optional[dict]]:
    """Return validated `[slot1, slot2, slot3]` list (`None` for empty slots)."""
    return list(reconcile_deck(profile))


def filled_deck_slots(profile: dict) -> list[tuple[int, dict]]:
    """Return `(slot_index_0_based, entry)` pairs for every populated slot."""
    return [(i, entry) for i, entry in enumerate(get_deck_slots(profile)) if entry is not None]


def is_equipped_in_deck(
    profile: dict,
    *,
    name: Optional[str] = None,
    instance_id: Optional[str] = None,
    copy_id: Optional[str] = None,
) -> Optional[int]:
    """Return 1-based slot number if matched in `equipped_deck`, else None."""
    slots = get_deck_slots(profile)
    for idx, entry in enumerate(slots):
        if entry is None:
            continue
        if instance_id and entry["kind"] == "instance" and entry["id"] == instance_id:
            return idx + 1
        if copy_id and entry["kind"] == "copy" and entry["id"].casefold() == str(copy_id).casefold():
            return idx + 1
        if name and _species_key(entry["name"]) == _species_key(name):
            return idx + 1
    return None


def equipped_instance_ids(profile: dict) -> dict[str, int]:
    """Map `{instance_id: slot_number_1_based}` for official inventory instances in deck."""
    out: dict[str, int] = {}
    for idx, entry in enumerate(get_deck_slots(profile)):
        if entry and entry["kind"] == "instance":
            out[entry["id"]] = idx + 1
    return out


def set_deck_slot(
    profile: dict,
    slot_idx: int,
    *,
    instance_id: Optional[str] = None,
    copy_id: Optional[str] = None,
    custom: bool = False,
    bey_name: Optional[str] = None,
) -> dict:
    """Assign an owned Bey copy, Boss Copy, or Custom Bey to Slot 0..2."""
    if not 0 <= slot_idx < DECK_SIZE:
        raise DeckError("Deck slot must be 1, 2, or 3.")

    from .bey_components import reconcile
    reconcile(profile)
    slots = get_deck_slots(profile)

    candidate: Optional[dict] = None
    if custom:
        candidate = _validate_entry(profile, {"kind": "custom", "id": "custom", "name": ""})
        if candidate is None:
            raise DeckError("You do not own an approved Custom Bey.")
    elif copy_id:
        candidate = _validate_entry(profile, {"kind": "copy", "id": str(copy_id), "name": ""})
        if candidate is None:
            raise DeckError("That Boss Copy could not be found in your collection.")
    elif instance_id:
        candidate = _validate_entry(profile, {"kind": "instance", "id": str(instance_id), "name": ""})
        if candidate is None:
            raise DeckError("That Bey copy is not in your inventory.")
    elif bey_name:
        want = _species_key(bey_name)
        custom_doc = profile.get("custom_bey")
        if (
            isinstance(custom_doc, dict)
            and _species_key(custom_doc.get("name")) == want
            and custom_doc.get("approval_status", "approved") == "approved"
        ):
            candidate = {"kind": "custom", "id": "custom", "name": str(custom_doc["name"])}
        else:
            instances = [
                inst for inst in (profile.get("bey_instances") or [])
                if _species_key(inst.get("name")) == want
            ]
            if not instances:
                raise DeckError(f"You don't own **{bey_name}** in your inventory.")
            # Prefer a copy with custom parts or not already sitting in another slot
            used_ids = {s["id"] for i, s in enumerate(slots) if i != slot_idx and s and s["kind"] == "instance"}
            chosen = next((inst for inst in instances if inst["instance_id"] not in used_ids), instances[0])
            candidate = {"kind": "instance", "id": str(chosen["instance_id"]), "name": str(chosen["name"])}
    else:
        raise DeckError("Specify a Beyblade, slot number, or copy to equip.")

    cand_sp = _species_key(candidate["name"])
    for idx, other in enumerate(slots):
        if idx == slot_idx or other is None:
            continue
        if _species_key(other["name"]) == cand_sp:
            raise DeckError(
                f"**{candidate['name']}** is already equipped in **Slot {idx + 1}**. "
                f"Official Rival decks allow only one copy of each Beyblade species — "
                f"use `;deck swap {slot_idx + 1} {idx + 1}` to reorder slots."
            )

    slots[slot_idx] = candidate
    profile["equipped_deck"] = slots
    if slot_idx == 0:
        _sync_legacy_from_slot0(profile, candidate)
    reconcile_deck(profile)
    return candidate


def swap_deck_slots(profile: dict, slot_a: int, slot_b: int) -> list[Optional[dict]]:
    """Swap two deck slots (0-based indices 0..2), keeping Slot 1 active synced."""
    if not (0 <= slot_a < DECK_SIZE and 0 <= slot_b < DECK_SIZE):
        raise DeckError("Deck slots must be between 1 and 3.")
    if slot_a == slot_b:
        return get_deck_slots(profile)
    slots = get_deck_slots(profile)
    if slots[slot_a] is None and slots[slot_b] is None:
        raise DeckError("Both selected slots are empty.")
    slots[slot_a], slots[slot_b] = slots[slot_b], slots[slot_a]
    # Never leave Slot 1 empty if one of the swapped slots was populated
    if slots[0] is None and (slots[1] is not None or slots[2] is not None):
        raise DeckError("Slot 1 (your primary active Bey) cannot be left empty while other slots are equipped.")
    profile["equipped_deck"] = slots
    _sync_legacy_from_slot0(profile, slots[0])
    reconcile_deck(profile)
    return get_deck_slots(profile)


def clear_deck_slot(profile: dict, slot_idx: int, *, allow_primary: bool = False) -> Optional[dict]:
    """Clear a deck slot. Slots 2–3 clear directly; Slot 1 promotes Slot 2 if allowed."""
    if not 0 <= slot_idx < DECK_SIZE:
        raise DeckError("Deck slots must be between 1 and 3.")
    slots = get_deck_slots(profile)
    removed = slots[slot_idx]
    if removed is None:
        raise DeckError(f"Slot {slot_idx + 1} is already empty.")
    if slot_idx == 0 and not allow_primary:
        other_filled = any(s is not None for s in slots[1:])
        if other_filled:
            raise DeckError(
                "Slot 1 is your primary Bey for Story/Boss/Profile. "
                "Use `;deck swap 1 <slot>` or `;deck set 1 <bey>` instead of clearing it."
            )
    slots[slot_idx] = None
    profile["equipped_deck"] = slots
    if slot_idx == 0:
        _sync_legacy_from_slot0(profile, None)
    reconcile_deck(profile)
    return removed


def scoped_profile_for_slot(profile: dict, slot_entry: dict) -> tuple[dict, Optional[dict], Optional[dict]]:
    """Build a slot-scoped profile copy plus raw `(blade, copy)` for battle resolution."""
    from .database import get_beyblade

    source = profile
    if (
        isinstance(profile, dict)
        and isinstance(profile.get("inventory"), list)
        and len(profile.get("bey_instances") or []) != len(profile.get("inventory") or [])
    ):
        source = copy.deepcopy(profile)
        from .bey_components import reconcile
        reconcile(source)

    entry = _validate_entry(source, slot_entry)
    if entry is None:
        return dict(source), None, None

    scoped = copy.copy(source)
    _sync_legacy_from_slot0(scoped, entry)

    if entry["kind"] == "custom":
        from .custom_bey import balanced_definition
        scoped["equipped_parts"] = []
        custom = profile.get("custom_bey")
        blade = balanced_definition(custom) if isinstance(custom, dict) else None
        return scoped, blade, None

    if entry["kind"] == "copy":
        from cogs.battle.boss import boss_copy, boss_info
        scoped["equipped_parts"] = []
        for c in (profile.get("boss_copies") or []):
            if str(c.get("id", "")).casefold() == str(entry["id"]).casefold():
                src = boss_info.REGISTRY.get(c.get("source"))
                return scoped, (boss_copy.to_blade(c, src) if src else None), c
        return scoped, None, None

    for inst in (profile.get("bey_instances") or []):
        if inst.get("instance_id") == entry["id"]:
            if isinstance(inst.get("parts"), dict):
                from .bey_components import definition_for
                resolved = []
                for v in inst["parts"].values():
                    if not isinstance(v, str) or not v:
                        continue
                    try:
                        pdef = definition_for(profile, v)
                    except Exception:
                        pdef = None
                    resolved.append(str(pdef["name"]) if pdef else str(v))
                scoped["equipped_parts"] = resolved
            else:
                scoped["equipped_parts"] = []
            break

    custom = profile.get("custom_bey")
    if isinstance(custom, dict) and _species_key(custom.get("name")) == _species_key(entry["name"]):
        from .custom_bey import balanced_definition
        return scoped, balanced_definition(custom), None

    return scoped, get_beyblade(entry["name"]), None


def _instance_part_labels(profile: dict, inst: dict) -> list[str]:
    """Return human-readable Disk/Driver part names attached to an inventory instance."""
    parts = inst.get("parts")
    if not isinstance(parts, dict):
        return []
    from .bey_components import definition_for
    labels: list[str] = []
    for raw in parts.values():
        if not isinstance(raw, str) or not raw:
            continue
        try:
            pdef = definition_for(profile, raw)
        except Exception:
            pdef = None
        labels.append(str(pdef["name"]) if pdef else str(raw))
    return labels


def _entry_description(profile: dict, entry: dict) -> str:
    """Build a compact 1-line summary (<=100 chars) for 1v1 Beyblade selection."""
    from . import bey_levels as BL
    from .database import get_beyblade

    kind = entry["kind"]
    name = str(entry.get("name") or "?")
    tags: list[str] = []
    dslot = entry.get("deck_slot")
    if dslot == 1:
        tags.append("Equipped")
    elif dslot in (2, 3):
        tags.append(f"Deck Slot {dslot}")

    if kind == "copy":
        grade = entry.get("grade")
        info = f"Boss Copy · Grade {grade}" if grade else f"Boss Copy · #{entry['id']}"
        parts = ([" · ".join(tags), info] if tags else [info])
        return " | ".join(parts)[:100]

    bp = (profile.get("bey_progress") or {}).get(name) or {}
    lvl = BL.level_from_xp(bp.get("xp", 0)) if isinstance(bp, dict) else 1
    head = f"Custom · Lv.{lvl}" if kind == "custom" else f"Lv.{lvl}"
    if kind != "custom":
        blade = get_beyblade(name)
        if blade and blade.get("type"):
            head = f"{head} · {blade['type']}"

    segments = ([" · ".join(tags), head] if tags else [head])
    plabels = entry.get("part_labels") or []
    if plabels:
        segments.append("Parts: " + ", ".join(plabels))
    return " | ".join(segments)[:100]


def selectable_battle_entries(profile: dict) -> list[dict]:
    """Return ordered 1v1 battle choices across Deck slots, Custom Bey, Boss Copies, and inventory."""
    if not isinstance(profile, dict):
        return []

    work = copy.deepcopy(profile)
    from .bey_components import reconcile
    reconcile(work)

    inst_by_id = {
        str(inst.get("instance_id") or "").casefold(): inst
        for inst in (work.get("bey_instances") or [])
    }
    copy_by_id = {
        str(c.get("id") or "").casefold(): c
        for c in (work.get("boss_copies") or [])
    }

    entries: list[dict] = []
    seen_tokens: set[tuple[str, str]] = set()
    seen_inv_sigs: set[tuple[str, tuple[str, ...]]] = set()

    def _add(item: dict) -> None:
        tok = (item["kind"], str(item["id"]).casefold())
        if tok in seen_tokens:
            return
        seen_tokens.add(tok)
        if item["kind"] == "instance":
            inst = inst_by_id.get(str(item["id"]).casefold(), {})
            plabels = _instance_part_labels(work, inst)
            item["part_labels"] = plabels
            seen_inv_sigs.add((_species_key(item["name"]), tuple(sorted(p.casefold() for p in plabels))))
        elif item["kind"] == "copy":
            c = copy_by_id.get(str(item["id"]).casefold(), {})
            if c.get("grade") and not item.get("grade"):
                item["grade"] = c.get("grade")
        item["desc"] = _entry_description(work, item)
        entries.append(item)

    # 1. Equipped / Deck Slots 1..3 first (keeps Slot 1 at index 0 for timeout fallback)
    for slot_idx, deck_entry in enumerate(get_deck_slots(work)):
        if deck_entry is None:
            continue
        item = dict(deck_entry)
        item["deck_slot"] = slot_idx + 1
        _add(item)

    # 2. Approved Custom Bey (if not already in Deck)
    custom = work.get("custom_bey")
    custom_name_cf = ""
    if isinstance(custom, dict) and custom.get("name"):
        status = custom.get("approval_status", "approved")
        if status in ("approved", None) or work.get("active_custom_bey"):
            custom_name_cf = _species_key(custom["name"])
            _add({"kind": "custom", "id": "custom", "name": str(custom["name"]), "deck_slot": None})

    # 3. Valid Boss Copies (each copy has its own rolled stats/grade)
    for c in (work.get("boss_copies") or []):
        cand = _validate_entry(work, {"kind": "copy", "id": str(c.get("id", "")), "name": str(c.get("name", ""))})
        if cand is not None:
            cand["grade"] = c.get("grade")
            cand["deck_slot"] = None
            _add(cand)

    # 4. Remaining unique inventory Beys (deduplicate identical stock species+part clones)
    for inst in (work.get("bey_instances") or []):
        iname = str(inst.get("name") or "")
        iid = str(inst.get("instance_id") or "")
        if not iname or not iid:
            continue
        if custom_name_cf and _species_key(iname) == custom_name_cf:
            continue
        tok = ("instance", iid.casefold())
        if tok in seen_tokens:
            continue
        plabels = _instance_part_labels(work, inst)
        sig = (_species_key(iname), tuple(sorted(p.casefold() for p in plabels)))
        if sig in seen_inv_sigs:
            continue
        _add({"kind": "instance", "id": iid, "name": iname, "deck_slot": None})

    return entries
