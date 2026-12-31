"""Bound player-market prices and restore invalid legacy escrow safely."""
from __future__ import annotations

import copy
import time

from .character_registry import REGISTRY
from .database import bump_shop_rewards_revision

MIN_PRICE = 100
MAX_PRICE = 100_000_000
PRICE_CAPS = {
    "common": 100_000, "rare": 250_000, "epic": 1_000_000,
    "legendary": 5_000_000, "mythic": 20_000_000,
    "ultimate": 50_000_000, "exclusive": MAX_PRICE,
}
PRICE_RULES = ("Price caps: Common 100k · Rare 250k · Epic 1M · "
               "Legendary 5M · Mythic 20M · Ultimate 50M · Exclusive/other 100M. "
               "Over-cap listings trigger a 24-hour marketplace timeout.")
MAX_LISTINGS = 10
TIMEOUT_SECONDS = 86_400
TIMEOUT_FIELD = "marketplace_timeout_until"


def price_cap(name: str) -> int:
    blade = REGISTRY.find_bey(name) or {}
    return PRICE_CAPS.get(str(blade.get("rarity", "")).casefold(), MAX_PRICE)


def format_price(amount: int) -> str:
    """Compact display only; retain every coin, without float rounding."""
    sign = "-" if amount < 0 else ""
    value = abs(amount)
    for digits, suffix in ((12, "T"), (9, "B"), (6, "M"), (3, "k")):
        unit = 10 ** digits
        if value >= unit:
            whole, remainder = divmod(value, unit)
            decimal = f"{remainder:0{digits}d}".rstrip("0")
            return f"{sign}{whole}{'.' + decimal if decimal else ''}{suffix}"
    return f"{amount}"


def parse_price(raw):
    """Return bounded integer or MAX_PRICE+1 for positive oversized input.

    Never convert arbitrary-length untrusted decimal strings to Python ints.
    """
    if type(raw) is int:
        return min(raw, MAX_PRICE + 1)
    if isinstance(raw, str) and raw.isascii() and raw.isdecimal():
        digits = raw.lstrip("0") or "0"
        if len(digits) > len(str(MAX_PRICE)):
            return MAX_PRICE + 1
        return min(int(digits), MAX_PRICE + 1)
    return None


def valid_price(listing: dict) -> bool:
    if not isinstance(listing, dict) or not isinstance(listing.get("bey_name"), str) or listing.get("marketplace_quarantined"):
        return False
    price = parse_price(listing.get("price"))
    return price is not None and MIN_PRICE <= price <= price_cap(listing.get("bey_name", ""))


def timeout_until(profile: dict) -> float:
    try:
        return float(profile.get(TIMEOUT_FIELD, 0) or 0)
    except (ValueError, TypeError, OverflowError):
        return 0


def restricted(profile: dict, now=None) -> bool:
    return timeout_until(profile) > (time.time() if now is None else now)


def restrict(profile: dict, now=None) -> None:
    now = time.time() if now is None else now
    if not restricted(profile, now):
        profile[TIMEOUT_FIELD] = now + TIMEOUT_SECONDS
        bump_shop_rewards_revision(profile)


def timeout_message(profile: dict) -> str:
    return (f"🛑 Marketplace access is suspended until <t:{int(timeout_until(profile))}:F> "
            f"(<t:{int(timeout_until(profile))}:R>). You can still cancel your own listings.")


def needs_cleanup(profile: dict) -> bool:
    return any(not valid_price(item) for item in (profile.get("marketplace_listings") or []))


def restore_listing(profile: dict, listing: dict) -> None:
    from .bey_components import attach_bey
    if listing.get("component_bundle"):
        attach_bey(profile, listing["component_bundle"])
    else:
        profile.setdefault("inventory", []).append(listing["bey_name"])
    profile["marketplace_listings"].remove(listing)


def cleanup(profile: dict, now=None) -> tuple[int, int]:
    """Called under profile transaction. Invalid escrow never sells.

    A damaged/conflicting old bundle is retained for manual cancellation rather
    than discarded. Mark it to avoid extending a timeout on every restart.
    """
    returned = pending = 0
    listings = profile.get("marketplace_listings") or []
    for index in range(len(listings) - 1, -1, -1):
        listing = profile["marketplace_listings"][index]
        if valid_price(listing):
            continue
        if not isinstance(listing, dict) or not isinstance(listing.get("bey_name"), str):
            pending += 1
            continue
        price = parse_price(listing.get("price"))
        abusive = price is not None and price > price_cap(listing.get("bey_name", ""))
        if abusive and not listing.get("marketplace_quarantined"):
            restrict(profile, now)
        trial = copy.deepcopy(profile)
        try:
            restore_listing(trial, trial["marketplace_listings"][index])
        except (ValueError, KeyError, TypeError):
            if not listing.get("marketplace_quarantined"):
                listing["marketplace_quarantined"] = True
                bump_shop_rewards_revision(profile)
            pending += 1
            continue
        profile.clear()
        profile.update(trial)
        bump_shop_rewards_revision(profile)
        returned += 1
    return returned, pending
