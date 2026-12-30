"""Exact-copy bulk quick-sale quotes, using existing economy and protection rules."""
from collections import Counter
from dataclasses import dataclass, field

from .bey_components import reconcile
from .bey_favorites import protected_sale_ids, settle_auto_sale
from .character_registry import REGISTRY
from .availability import is_owner_bound


@dataclass
class SaleGroup:
    key: str
    name: str
    rarity: str
    price: int
    owned: int = 0
    ids: list[str] = field(default_factory=list)

    @property
    def count(self):
        return len(self.ids)

    @property
    def value(self):
        return self.count * self.price


def build_quote(profile, user_id):
    """Group all eligible official Beys by species; never return protected IDs."""
    from cogs.economy.shop import BEY_QUICKSELL_VALUE, BEY_QUICKSELL_BLOCKED
    from cogs.battle.corruption import has_corruption_access, is_storm_spriggan
    from .corruption_progress import CS_PLUS_KEY
    reconcile(profile)
    protected = protected_sale_ids(profile)
    custom_data = profile.get("custom_bey")
    custom = str(custom_data.get("name", "")).casefold() if isinstance(custom_data, dict) else ""
    legacy_cs = bool(profile.get(CS_PLUS_KEY)) or has_corruption_access(user_id)
    groups = {}
    definitions = {}
    for entry in profile["bey_instances"]:
        name = entry["name"]
        if name.casefold() == custom:
            continue
        if name not in definitions:
            definitions[name] = REGISTRY.find_bey(name)
        blade = definitions[name]
        if (not blade or is_owner_bound(blade) or
                (legacy_cs and is_storm_spriggan(blade))):
            continue
        rarity = blade.get("rarity")
        if rarity in BEY_QUICKSELL_BLOCKED or rarity not in BEY_QUICKSELL_VALUE:
            continue
        key = blade["id"]
        group = groups.get(key)
        if group is None:
            group = groups[key] = SaleGroup(key, blade["name"], rarity, BEY_QUICKSELL_VALUE[rarity])
        group.owned += 1
        if entry["instance_id"] not in protected:
            group.ids.append(entry["instance_id"])
    return [g for g in groups.values() if g.count]


def restrict_quote(original, fresh):
    """Intersect a quote with new eligibility, never substitute another copy."""
    current = {g.key: g for g in fresh}
    result = []
    for old in original:
        new = current.get(old.key)
        if not new or new.price != old.price:
            continue
        ids = set(new.ids)
        matched = [iid for iid in old.ids if iid in ids]
        if matched:
            result.append(SaleGroup(old.key, old.name, old.rarity, old.price, new.owned, matched))
    return result


def settle_bulk_sale(profile, user_id, quote):
    """One profile mutation: repeat protections, remove exact IDs, pay once.

    Unlike duplicate-only commands, Bulk Sell may remove the last unprotected
    copy of a species. Mounted parts are returned to the available parts
    inventory (the existing automatic duplicate-sale behavior).
    """
    current = restrict_quote(quote, build_quote(profile, user_id))
    prices = {iid: group.price for group in current for iid in group.ids}
    return settle_auto_sale(profile, prices, keep_one=False)


def duplicate_sale_prices(profile, user_id, requested_ids):
    """Quote exact duplicate IDs using the same restrictions as Bulk Sell.

    Keep one copy of each species even if another copy was sold or traded
    between a catch/booster result and its confirmation prompt.
    """
    requested = set(requested_ids)
    eligible = {iid: group.price for group in build_quote(profile, user_id) for iid in group.ids}
    entries = profile["bey_instances"]
    counts = Counter(e["name"].casefold().strip() for e in entries)
    prices = {}
    for entry in entries:
        iid = entry["instance_id"]
        key = entry["name"].casefold().strip()
        if iid in requested and iid in eligible and counts[key] > 1:
            prices[iid] = eligible[iid]
            counts[key] -= 1
    return prices


def settle_duplicate_sale(profile, user_id, prices_by_id):
    """Revalidate both exact physical eligibility and quoted prices at commit."""
    current = duplicate_sale_prices(profile, user_id, prices_by_id)
    valid = {iid: price for iid, price in prices_by_id.items() if current.get(iid) == price}
    return settle_auto_sale(profile, valid)
