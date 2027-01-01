"""Authorized direct awards of earned Corruption, bound to a new physical Bey.

UI/admin authorization lives at the callers. This module validates the chosen
form and the actual recipient, and performs the inventory and Corruption write
inside one profile transaction. It never touches legacy CS+ entitlements.
"""
from __future__ import annotations

import time

from . import corruption_progress as P
from .availability import owned_by
from .bey_components import reconcile
from .character_registry import REGISTRY
from .inventory import can_add
from . import bey_levels as BL

NORMAL = "NORMAL"
TURBO = "CS_TURBO"


def choices():
    result = [(NORMAL, "Normal (no Corruption)")]
    result.extend((f.code, f.code) for f in P.FORMS)
    result.append(("CS", "CS"))
    if getattr(P, TURBO, None) is not None:
        result.append((TURBO, "CS Turbo"))
    return result


def selection(value):
    if value is None:
        return None
    key = str(value).strip().upper().replace("-", "_").replace(" ", "_")
    if key == NORMAL:
        return None
    if key == TURBO and getattr(P, TURBO, None) is None:
        raise P.CorruptionError("CS Turbo is not available on this server version yet.")
    if key not in {k for k, _ in choices() if k != NORMAL}:
        raise P.CorruptionError("Select an earned Corruption form: " + ", ".join(label for _, label in choices()) + ".")
    return key


def label(value):
    return "CS Turbo" if value == TURBO else value


def validate(blade, chosen, *, recipient=None):
    """Reject unsupported forms/species; do not grant a weaker form silently."""
    key = selection(chosen)
    if key is None:
        return None
    bid = P.bey_id(blade or {})
    canonical = REGISTRY.find_bey(bid) if bid else None
    if not canonical:
        raise P.CorruptionError("Corruption can only be awarded to an official Beyblade.")
    if dialogue := P.rejection_dialogue(bid):
        raise P.CorruptionRejected(dialogue)
    if recipient is not None:
        if not owned_by(canonical, recipient):
            raise P.CorruptionError("This Bey is owner-bound and cannot be granted with Corruption to this player.")
        from cogs.battle.corruption import is_storm_spriggan, has_corruption_access
        if is_storm_spriggan(canonical) and has_corruption_access(recipient):
            raise P.CorruptionError("This player's Storm Spriggan already uses legacy Corruption; its earned form cannot be overridden.")
    return key


def grant(profile, blade, chosen, *, recipient, level=1, now=None):
    """Append one new copy and set only its selected earned form immediately.

    Caller must be inside mutate_user; a failed validation raises before any
    mutation, or rolls the entire write back. Capacity refusal returns None.
    """
    key = validate(blade, chosen, recipient=recipient)
    if key is None:
        raise P.CorruptionError("A Corruption award needs an earned form.")
    if not can_add(profile):
        return None
    canonical = REGISTRY.find_bey(P.bey_id(blade))
    name = canonical["name"]
    profile.setdefault("inventory", []).append(name)
    if profile.get("active_beyblade") is None:
        profile["active_beyblade"] = name
    reconcile(profile)
    iid = profile["bey_instances"][-1]["instance_id"]
    apply_award_to_new_instance(profile, iid, canonical, key, now=now)
    progress = BL.entry_for(profile, name)
    progress["xp"] = max(int(progress.get("xp", 0) or 0), BL.xp_for_level(level))
    return iid


def apply_award_to_new_instance(profile, iid, canonical, key, *, now=None):
    """Apply a validated earned form to a newly allocated physical instance.

    Used only by authorized award transactions after their inventory append
    and reconciliation. Never use this to modify an existing fused copy.
    """
    now = time.time() if now is None else now
    state, created = P.begin_fusion(profile, iid, canonical["id"], now=now)
    if not created:
        raise P.CorruptionError("The new Corruption copy could not be identified.")
    stage = len(P.FORMS) if key in ("CS", TURBO) else next(i for i, f in enumerate(P.FORMS, 1) if f.code == key)
    state.update(form=stage, cs=key in ("CS", TURBO), boost=1 if stage >= P.BOOST_UNLOCK else 0,
                 ready_at=now, fusion_seconds=P.FUSION_SECONDS)
    if key == TURBO:
        state["cs_turbo"] = True
    # A direct award is not a delayed fusion: no misleading fusion-complete DM.
    state[P.FUSION_NOTICE_STATUS] = "admin_award"
    profile[P.REVISION] = int(profile.get(P.REVISION, 0) or 0) + 1
