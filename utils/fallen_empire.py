"""Persistent, non-collectible Fallen Empire passes and sacrifice materials.

All mutations are performed under the same profile transaction as vote credits,
battle settlement, or CS ascension. A stale whole-profile save cannot overwrite
this independent ledger.
"""
from __future__ import annotations

from copy import deepcopy
import time

KEY = "fallen_empire"
PASSES_PER_VOTE = 2
LEASE_SECONDS = 600


class EmpireError(ValueError):
    pass


def _state(profile):
    return profile.setdefault(KEY, {"passes": 0, "clones": 0, "story_seen": False})


def passes(profile):
    return max(0, int((profile.get(KEY) or {}).get("passes", 0) or 0))


def clones(profile):
    return max(0, int((profile.get(KEY) or {}).get("clones", 0) or 0))


def story_seen(profile):
    return bool((profile.get(KEY) or {}).get("story_seen"))


def free_available(profile):
    """One free completed attempt per player, independent of vote balances.

    Legacy entries that have already started an encounter count as used.
    An explicitly refunded free reservation may retry without replaying lore.
    """
    st = profile.get(KEY) or {}
    return not bool(st.get("free_used", st.get("story_seen", False)))


def _refund(profile, reservation):
    st = _state(profile)
    if reservation.get("free", False):
        st["free_used"] = False
    else:
        st["passes"] = passes(profile) + 1


def preserve(incoming, current):
    if current and KEY in current:
        incoming[KEY] = deepcopy(current[KEY])
    else:
        incoming.pop(KEY, None)


def grant_vote(profile):
    _state(profile)["passes"] = passes(profile) + PASSES_PER_VOTE
    return PASSES_PER_VOTE


def recover_expired(profile, now=None):
    now = time.time() if now is None else now
    st = _state(profile)
    active = st.get("active")
    if active and float(active.get("expires_at", 0)) <= now:
        st.pop("active", None)
        _refund(profile, active)
        return True
    return False


def reserve(profile, token, now=None):
    now = time.time() if now is None else now
    recover_expired(profile, now)
    st = _state(profile)
    if st.get("active"):
        raise EmpireError("You already have a Fallen Empire challenge in progress.")
    free = free_available(profile)
    if free:
        st["free_used"] = True
    else:
        if passes(profile) < 1:
            raise EmpireError("You need an Azeroth Boss Battle Pass. Use /vote to earn 2.")
        st["passes"] = passes(profile) - 1
    st["story_seen"] = True
    st["active"] = {"token": token, "expires_at": now + LEASE_SECONDS, "free": free}
    return "free" if free else "pass"


def renew(profile, token, now=None):
    active = _state(profile).get("active")
    if not active or active.get("token") != token:
        return False
    active["expires_at"] = (time.time() if now is None else now) + LEASE_SECONDS
    return True


def settle(profile, token, outcome):
    if outcome not in ("win", "loss", "abort"):
        raise ValueError("Invalid Fallen Empire outcome")
    st = _state(profile)
    active = st.get("active")
    if not active or active.get("token") != token:
        return False
    st.pop("active", None)
    if outcome == "win":
        st["clones"] = clones(profile) + 1
    elif outcome == "abort":
        _refund(profile, active)
    return True


def consume_clones(profile, count):
    if not 0 <= count <= clones(profile):
        raise EmpireError("The Azeroth Clone balance changed. Reopen the panel.")
    if count:
        _state(profile)["clones"] = clones(profile) - count
