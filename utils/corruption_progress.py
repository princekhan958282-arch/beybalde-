"""Persistent, owner/physical-Bey-bound Corruption progression.

Call mutating operations inside database.mutate_user. Never transfer these
records with inventory bundles, and never infer entitlement from a Bey name.
"""
from __future__ import annotations

import time
from dataclasses import dataclass

from .character_registry import REGISTRY, slug

FUSION_SECONDS = 24 * 3600
LEGACY_FUSION_SECONDS = 48 * 3600
KEY = "corruption_progress"
ESSENCE_KEY = "dark_essence"
REVISION = "corruption_inventory_revision"
RISK_KEY = "unknown_risk_lease"
RISK_SECONDS = 15 * 60
CS_PLUS_KEY = "storm_spriggan_cs_plus"
REJECTION_NOTICES = "corruption_rejection_notices"
FUSION_NOTICE_STATUS = "fusion_notice_status"
PERSISTENT_FIELDS = (KEY, ESSENCE_KEY, REVISION, RISK_KEY, CS_PLUS_KEY, REJECTION_NOTICES, "corruption_win_receipts", "corruption_opponents", "unknown_org_completed")
AZEROTH_ID = "BB041"

# Use canonical registry names, not user-visible aliases or equipped labels.
# These lineages can fight Unknown, but will not accept a new Corruption fusion.
NEMESIS_ID = "BB168"
# Canonical IDs keep allowed variants independent from the family-wide rule.
VALKYRIE_FUSION_EXCEPTIONS = frozenset(("BB089", "BB142"))
NEMESIS_REJECTION_DIALOGUE = "You dare offer corruption to a god? I do not inherit power. I am its origin. Even the abyss kneels before me."
REJECTION_DIALOGUES = {
    "longinus": "The dragon roars, shattering the chains of darkness. ‘I bow to no master. My power is my own.’",
    "azeroth": "Azeroth's ancient abyss consumes the foreign darkness. ‘Your corruption cannot corrupt the void itself.’",
    "valkyrie": "A brilliant light erupts from the blade. ‘I will carry my blader to victory, but never at the cost of my soul.’",
    "fafnir": "The dragon absorbs the darkness, then dispels it. ‘I take power on my own terms. Your curse has no hold over me.’",
    "lionheart": "A golden lion rises, scattering the curse. ‘A sovereign does not kneel to the shadows. My pride remains unbroken.’",
}



@dataclass(frozen=True)
class Form:
    code: str
    copies: int
    hits: int
    stat_mult: float
    move_mult: float
    turns: int
    stamina_cost_mult: float = 1.0


FORMS = (
    Form("C", 0, 10, 1.10, 2.0, 2),
    Form("AC", 100, 8, 1.20, 2.25, 3),
    Form("HC", 200, 6, 1.35, 2.5, 4),
    Form("DC", 300, 5, 1.50, 2.75, 5),
    Form("FC", 400, 4, 1.65, 3.0, 6),
    Form("EC", 500, 2, 1.80, 3.5, 8),
    Form("MC", 600, 1, 1.90, 3.75, 9),
)
CS = Form("CS", 0, 1, 2.0, 4.0, 30, 3.0)
CS_TURBO = Form("CS Turbo", 0, 1, 2.0, 4.0, 40, 2.0)
CS_SACRIFICE = 5
TURBO_SACRIFICE = 50
BOOST_UNLOCK = 5
BOOST_MAX = 10
BOOST_TURNS = 10
BOOST_STEP = 0.07
ESSENCE_REWARDS = {"pvp": 1, "ranked": 3, "story": 5}
FARM_WINDOW = 24 * 3600


class CorruptionError(ValueError):
    pass


class CorruptionRejected(CorruptionError):
    """An otherwise eligible winning physical Bey refuses a new fusion."""


def rejection_dialogue(bid):
    canonical = REGISTRY.find_bey(bid)
    if canonical is None:
        return None
    if canonical["id"] in VALKYRIE_FUSION_EXCEPTIONS:
        return None
    if canonical["id"] == NEMESIS_ID:
        return NEMESIS_REJECTION_DIALOGUE
    tokens = set(slug(canonical["name"]).split("_"))
    return next((line for family, line in REJECTION_DIALOGUES.items()
                 if family in tokens), None)


def instance(profile, iid):
    return next((x for x in profile.get("bey_instances", [])
                 if x.get("instance_id") == iid), None)


def bey_id(blade):
    canonical = REGISTRY.find_bey(blade.get("id") or blade.get("base_name") or blade.get("name") or "")
    return str(canonical.get("id")) if canonical else None


def owned_record(profile, iid):
    entry = instance(profile, iid)
    state = (profile.get(KEY) or {}).get(iid)
    if not entry or not isinstance(state, dict):
        return None
    blade = REGISTRY.find_bey(entry["name"])
    return state if blade and bey_id(blade) == state.get("bey_id") else None


def fusion_ready_at(state):
    # Older records stored a 48-hour deadline without a duration marker.
    # Shorten those in place logically, without resetting a timer or altering
    # the owner's earned form. New records carry their original duration.
    original_duration = float(state.get("fusion_seconds", LEGACY_FUSION_SECONDS))
    return float(state["ready_at"]) - max(0, original_duration - FUSION_SECONDS)


def ready(state, now=None):
    return bool(state and (time.time() if now is None else now) >= fusion_ready_at(state))


def form(state):
    level = int(state.get("form", 1))
    if state.get("cs") and level == len(FORMS):
        return CS_TURBO if state.get("cs_turbo") else CS
    return FORMS[level - 1]


def boost_level(state):
    if int(state.get("form", 1)) < BOOST_UNLOCK:
        return 0
    return max(1, min(BOOST_MAX, int(state.get("boost", 1))))


def begin_fusion(profile, iid, expected_bey_id, *, now=None):
    """Idempotently start fusion only if the winning physical copy is still owned."""
    entry = instance(profile, iid)
    blade = REGISTRY.find_bey(entry["name"]) if entry else None
    if not blade or bey_id(blade) != expected_bey_id:
        raise CorruptionError("The winning Bey is no longer owned.")
    records = profile.get(KEY) or {}
    if iid in records:
        return records[iid], False
    dialogue = rejection_dialogue(expected_bey_id)
    if dialogue:
        raise CorruptionRejected(dialogue)
    records = profile.setdefault(KEY, {})
    now = time.time() if now is None else now
    records[iid] = {
        "bey_id": expected_bey_id, "ready_at": now + FUSION_SECONDS,
        "fusion_seconds": FUSION_SECONDS,
        "form": 1, "boost": 0, "cs": False, "exclusive_wins": [],
    }
    return records[iid], True


def settle_unknown_victory(profile, iid, expected_bey_id, token, *, now=None):
    """Save the win's fusion, or persist a private rejection notice atomically."""
    try:
        record, created = begin_fusion(profile, iid, expected_bey_id, now=now)
    except CorruptionRejected as exc:
        notice = {
            "name": instance(profile, iid)["name"],
            "dialogue": str(exc),
        }
        pending = profile.setdefault(REJECTION_NOTICES, {})
        pending.setdefault(token, notice)
        return None, False, pending[token]
    return record, created, None


def pending_fusion_notices(profile, *, now=None):
    """Filter the durable records (including fusions that finished offline)."""
    return [iid for iid, state in (profile.get(KEY) or {}).items()
            if isinstance(state, dict) and not state.get(FUSION_NOTICE_STATUS)
            and ready(state, now) and owned_record(profile, iid)]


def finish_fusion_notice(profile, iid, expected_bey_id, deadline, status):
    state = owned_record(profile, iid)
    if state and state.get("bey_id") == expected_bey_id and fusion_ready_at(state) == deadline:
        state.setdefault(FUSION_NOTICE_STATUS, status)


def finish_rejection_notice(profile, token):
    (profile.get(REJECTION_NOTICES) or {}).pop(token, None)


def risk_instance(profile, now=None):
    risk = profile.get(RISK_KEY) or {}
    return risk.get("iid") if float(risk.get("until", 0)) > (time.time() if now is None else now) else None


def reserve_risk(profile, iid, expected_bey_id, token, *, now=None, allow_corrupted=False):
    now = time.time() if now is None else now
    if risk_instance(profile, now):
        raise CorruptionError("That Bey is already reserved for Unknown.")
    entry = instance(profile, iid)
    if (not entry or profile.get("active_bey_instance") != iid
            or profile.get("active_copy") or profile.get("active_custom_bey")
            or bey_id({"name": entry["name"]}) != expected_bey_id
            or (owned_record(profile, iid) and not allow_corrupted)):
        raise CorruptionError("Equip the same official Bey and retry." if allow_corrupted else
                              "Equip the same uncorrupted official Bey and retry.")
    profile[RISK_KEY] = {"iid": iid, "token": token, "until": now + RISK_SECONDS}


def refresh_risk(profile, token, *, now=None):
    risk = profile.get(RISK_KEY) or {}
    if risk.get("token") != token or not instance(profile, risk.get("iid")):
        raise CorruptionError("Unknown encounter reservation was lost.")
    risk["until"] = (time.time() if now is None else now) + RISK_SECONDS


def release_risk(profile, token):
    if (profile.get(RISK_KEY) or {}).get("token") == token:
        profile.pop(RISK_KEY, None)


def destroy_losing_bey(profile, iid, expected_bey_id, *, token=None):
    """Consume only the exact losing physical copy; replay is harmless."""
    from .bey_components import reconcile
    from .bey_deck import reconcile_deck
    reconcile(profile)
    item = instance(profile, iid)
    if not item or bey_id({"name": item["name"]}) != expected_bey_id:
        return None
    risk = profile.get(RISK_KEY) or {}
    if risk_instance(profile) == iid and risk.get("token") != token:
        raise CorruptionError("That Bey is locked by another Unknown attempt.")
    if risk.get("iid") == iid and risk.get("token") == token:
        release_risk(profile, token)
    index = next(i for i, e in enumerate(profile["bey_instances"]) if e["instance_id"] == iid)
    profile["inventory"].pop(index)
    profile["bey_instances"].pop(index)
    (profile.get(KEY) or {}).pop(iid, None)
    if profile.get("active_bey_instance") == iid:
        # Clear the destroyed selection. The game's usual inventory fallback
        # may equip another copy; its identity and species XP remain intact.
        profile["active_bey_instance"] = None
        profile["active_beyblade"] = None
    reconcile(profile)
    reconcile_deck(profile)
    profile[REVISION] = int(profile.get(REVISION, 0)) + 1
    return item["name"]


def _require_ready(profile, iid, now=None):
    state = owned_record(profile, iid)
    if not state:
        raise CorruptionError("This Bey has not inherited Corruption.")
    if not ready(state, now):
        raise CorruptionError("Corruption is still fusing with this Bey.")
    return state


def _feed_candidates(profile, bid, protected):
    from .bey_deck import equipped_instance_ids
    protected = set(protected) | set(equipped_instance_ids(profile)) | set(profile.get(KEY) or {})
    if risk_instance(profile):
        protected.add(risk_instance(profile))
    if profile.get("active_bey_instance"):
        protected.add(profile["active_bey_instance"])
    return [i for i, entry in enumerate(profile.get("bey_instances", []))
            if entry.get("instance_id") not in protected
            and (blade := REGISTRY.find_bey(entry.get("name", "")))
            and bey_id(blade) == bid]


def copies_available(profile, bid, protected=()):
    return len(_feed_candidates(profile, bid, protected))


def _consume(profile, bid, count, protected=()):
    """Preserve exact selected copies and return their components to storage."""
    from .bey_components import reconcile
    reconcile(profile)
    indexes = _feed_candidates(profile, bid, protected)
    if len(indexes) < count:
        raise CorruptionError(f"Need {count} unequipped, uncorrupted copies; have {len(indexes)}.")
    for i in reversed(indexes[:count]):
        profile["inventory"].pop(i)
        profile["bey_instances"].pop(i)
    # Entries removed in lockstep; reconcile releases their attached parts.
    reconcile(profile)


def upgrade_form(profile, iid, expected, *, now=None):
    st = _require_ready(profile, iid, now)
    old = int(st["form"])
    if old != expected:
        raise CorruptionError("Form changed. Reopen the panel.")
    if old >= len(FORMS):
        raise CorruptionError("Already at MC. CS has separate requirements.")
    _consume(profile, st["bey_id"], FORMS[old].copies, (iid,))
    profile[REVISION] = int(profile.get(REVISION, 0)) + 1
    st["form"] = old + 1
    if st["form"] == BOOST_UNLOCK:
        st["boost"] = 1
    return st["form"]


def upgrade_boost(profile, iid, expected, *, now=None):
    st = _require_ready(profile, iid, now)
    old = boost_level(st)
    if not old:
        raise CorruptionError("Corruption Boost unlocks at FC.")
    if old != expected or old >= BOOST_MAX:
        raise CorruptionError("Boost is at maximum or has changed. Reopen the panel.")
    price = old * 10
    balance = int(profile.get(ESSENCE_KEY, 0) or 0)
    if balance < price:
        raise CorruptionError(f"Need {price} Dark Essence; have {balance}.")
    profile[ESSENCE_KEY] = balance - price
    st["boost"] = old + 1
    return st["boost"]


def exclusive_roster():
    from .character_registry import load_beys
    return {str(b["id"]): str(b["name"]) for b in load_beys().values()
            if str(b.get("rarity", "")).casefold() == "exclusive"}


def missing_exclusives(state):
    return {bid: name for bid, name in exclusive_roster().items()
            if bid not in (state.get("exclusive_wins") or [])}


def azeroth_sacrifice_quote(profile, iid, *, turbo=False):
    from .fallen_empire import clones
    available_clones = clones(profile)
    originals = copies_available(profile, AZEROTH_ID, (iid,))
    cost = TURBO_SACRIFICE if turbo else CS_SACRIFICE
    return {"clones": available_clones, "originals": originals, "total": available_clones + originals,
            "use_clones": min(cost, available_clones), "use_originals": max(0, cost - available_clones)}


def _sacrifice_azeroth(profile, iid, *, turbo=False, expected_clones=None):
    from .fallen_empire import consume_clones
    cost = TURBO_SACRIFICE if turbo else CS_SACRIFICE
    quote = azeroth_sacrifice_quote(profile, iid, turbo=turbo)
    if quote["total"] < cost:
        raise CorruptionError(f"Need {cost} Azeroth sacrifices, have {quote['total']} eligible originals and clones.")
    if expected_clones is not None and quote["use_clones"] != expected_clones:
        raise CorruptionError("Your Azeroth sacrifice balance changed. Reopen the confirmation.")
    if quote["use_originals"]:
        _consume(profile, AZEROTH_ID, quote["use_originals"], (iid,))
    consume_clones(profile, quote["use_clones"])
    profile[REVISION] = int(profile.get(REVISION, 0)) + 1


def ascension(profile, iid, *, now=None, expected_clones=None):
    st = _require_ready(profile, iid, now)
    if st.get("cs"):
        raise CorruptionError("CS is already unlocked.")
    if int(st["form"]) != len(FORMS):
        raise CorruptionError("Reach MC first.")
    if missing_exclusives(st):
        raise CorruptionError("Defeat every Exclusive Bey first.")
    _sacrifice_azeroth(profile, iid, expected_clones=expected_clones)
    st["cs"] = True
    return True


def ascend_turbo(profile, iid, *, now=None, expected_clones=None):
    """Upgrade the same physical CS Bey; consume 50 units only once."""
    st = _require_ready(profile, iid, now)
    if not st.get("cs") or int(st["form"]) != len(FORMS):
        raise CorruptionError("Unlock CS first.")
    if st.get("cs_turbo"):
        raise CorruptionError("CS Turbo is already unlocked.")
    _sacrifice_azeroth(profile, iid, turbo=True, expected_clones=expected_clones)
    st["cs_turbo"] = True
    return True


def record_win(profile, iid, *, opponent_bey_id, opponent_key, mode,
               receipt, now=None):
    """Only called for eligible completed victories; same opponent once/day.

    Stable victory receipts prevent replay; the opponent cooldown prevents
    repeat farming even with fresh match receipts.
    """
    st = owned_record(profile, iid)
    now = time.time() if now is None else now
    if not ready(st, now) or mode not in ESSENCE_REWARDS or not opponent_key:
        return 0
    log = profile.setdefault("corruption_win_receipts", {})
    old = log
    if receipt in old:
        return 0
    opponents = profile.setdefault("corruption_opponents", {})
    opponents = {k: v for k, v in opponents.items() if now - float(v) < FARM_WINDOW}
    profile["corruption_opponents"] = opponents
    # A valid win against a distinct Exclusive Bey is recorded independently
    # of the Essence award, so a daily cooldown never blocks ascension progress.
    if int(st["form"]) == len(FORMS) and opponent_bey_id in exclusive_roster():
        wins = set(st.get("exclusive_wins") or [])
        wins.add(opponent_bey_id)
        st["exclusive_wins"] = sorted(wins)
    old[receipt] = now
    if opponent_key in opponents:
        return 0
    opponents[opponent_key] = now
    reward = ESSENCE_REWARDS[mode]
    profile[ESSENCE_KEY] = int(profile.get(ESSENCE_KEY, 0) or 0) + reward
    return reward


async def settle_session_win(session, *, mode, opponent_key=None):
    """Validate actual combat outcome and immutable selected physical slot."""
    from utils.database import mutate_user
    if getattr(session, "corruption_forfeit", False) or not getattr(session, "winner_id", None):
        return 0
    winner = int(session.winner_id)
    loser = next((p for p in session.players if int(p.id) != winner), None)
    player = next((p for p in session.players if int(p.id) == winner), None)
    if not loser or not player or session._is_npc(winner) or getattr(player, "bot", False):
        return 0
    if mode != "story" and (session._is_npc(loser.id) or getattr(loser, "bot", False)):
        return 0
    blade = session.blades[str(winner)]
    iid = (blade.get("component_snapshot") or {}).get("instance_id")
    if not iid:
        return 0
    snapshot = getattr(session, "_prefetch", {}).get(str(winner), {}).get("profile") or {}
    if not ready(owned_record(snapshot, iid)):
        return 0
    opponent_bey = bey_id(session.blades[str(loser.id)])
    return await mutate_user(winner, lambda p: record_win(
        p, iid, opponent_bey_id=opponent_bey,
        opponent_key=opponent_key or f"player:{loser.id}", mode=mode,
        receipt=f"battle:{session.corruption_receipt}"))
