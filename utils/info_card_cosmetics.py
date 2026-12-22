"""Permanent ;info-card cosmetics sold from the Profiles shop section."""
from __future__ import annotations

INFO_CARD_COSMETICS = {
    "beycbot_2ability": {
        "name": "BEYCBOT ;info Card",
        "price": 67_000,
        "description": "Futuristic cyan/gold ;info HUD made for Beys with exactly 2 abilities.",
        "required_abilities": 2,
    },
    "winter_stadium_info": {
        "name": "Winter Stadium ;info Card",
        "price": 0,
        "event_only": True,
        "description": "Exclusive 2026 Midnight Winter & Gold ;info card — works for all Beys.",
    },
}
DEFAULT_INFO_CARD_THEME = "default"


class InfoCardCosmeticError(Exception):
    pass


def owned_info_themes(profile: dict) -> list[str]:
    raw = profile.get("owned_info_card_themes")
    if not isinstance(raw, list):
        raw = []
    owned = [DEFAULT_INFO_CARD_THEME]
    for key in raw:
        if isinstance(key, str):
            key = key.strip().lower()
            if key in INFO_CARD_COSMETICS and key not in owned:
                owned.append(key)
    return owned


def equipped_info_theme(profile: dict) -> str:
    key = str(profile.get("equipped_info_card_theme") or DEFAULT_INFO_CARD_THEME).strip().lower()
    return key if key in owned_info_themes(profile) else DEFAULT_INFO_CARD_THEME


def grant_info_card_theme(profile: dict, theme_key: str, *, equip: bool = False) -> bool:
    """Grant an ;info card theme without charging coins. Returns True if newly unlocked."""
    key = str(theme_key).strip().lower()
    if key not in INFO_CARD_COSMETICS:
        raise InfoCardCosmeticError("Unknown ;info design.")
    owned = owned_info_themes(profile)
    newly_unlocked = key not in owned
    if newly_unlocked:
        profile["owned_info_card_themes"] = owned + [key]
    if equip:
        profile["equipped_info_card_theme"] = key
    return newly_unlocked


def apply_info_card_equip(profile: dict, theme_key: str) -> dict:
    key = str(theme_key).strip().lower()
    if key not in owned_info_themes(profile):
        raise InfoCardCosmeticError("You do not own that ;info design.")
    profile["equipped_info_card_theme"] = key
    name = "Default ;info Card" if key == DEFAULT_INFO_CARD_THEME else INFO_CARD_COSMETICS[key]["name"]
    return {"theme": key, "name": name}


def apply_info_card_purchase(profile: dict, theme_key: str) -> dict:
    key = str(theme_key).strip().lower()
    item = INFO_CARD_COSMETICS.get(key)
    if not item:
        raise InfoCardCosmeticError("That ;info design is not in the shop.")
    if item.get("event_only"):
        raise InfoCardCosmeticError(
            f"**{item['name']}** is an exclusive event reward and cannot be bought with Beycoins."
        )
    owned = owned_info_themes(profile)
    if key in owned:
        raise InfoCardCosmeticError(f"You already own **{item['name']}**.")
    try:
        coins = int(profile.get("coins", 0))
    except (TypeError, ValueError):
        raise InfoCardCosmeticError("Your balance could not be verified.") from None
    price = int(item["price"])
    if coins < price:
        raise InfoCardCosmeticError(
            f"**{item['name']}** costs 🪙 **{price:,}** — you have **{coins:,}**, "
            f"short by **{price - coins:,}**."
        )
    profile["coins"] = coins - price
    profile["owned_info_card_themes"] = owned + [key]
    profile["equipped_info_card_theme"] = key
    return {"theme": key, "name": item["name"], "spent": price, "coins": profile["coins"]}
