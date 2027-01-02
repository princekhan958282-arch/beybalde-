"""
redeem.py  —  🎟️ Redeem codes

Admin-issued reward codes. Useful for events, giveaways, apology payouts after
an outage, or partner servers.

    ;code create coins:5000 uses:100 days:7   (master only)
    ;code list                                (master only)
    ;code revoke <code>                       (master only)
    ;redeem <code>                            (everyone)

Reward spec is a comma-separated string so one code can grant several things:

    coins:5000              → Beycoins
    casino:2000             → casino coins
    blade:Dranzer           → a Beyblade at level 1\n    blade:Dranzer@75        → a Beyblade starting at level 75\n    blade:Dranzer@75#MC*20  → 20 Lv.75 MC Beys (admin only)
    premium:pro             → a 7-day premium pass
    coins:5000,casino:1000  → both

Each code tracks who redeemed it, so nobody can claim the same code twice even
if it has uses left.
"""

import time
from typing import Optional

import discord
from discord.ext import commands

from cogs.casino import casino_premium, casino_wallet
from cogs.economy.profile import fuzzy_find_beyblade
from utils.database import mutate_user

from .code_store import REDEEM_PATH, load, make_code, normalise, redeem_lock, save

MASTER_ID = 956773141265391676

# One mistyped zero shouldn't be able to mint a trillion coins into an economy
# whose entire supply is ~41M.
MAX_REWARD_AMOUNT = 10_000_000
MAX_BEY_REWARD_QUANTITY = 2_000

BEY_RARITIES_UP_TO_ULTIMATE: frozenset[str] = frozenset({
    "common", "uncommon", "rare", "epic", "legendary", "limited", "mythic", "ultimate",
})


def check_reward_rarity_cap(kind: str, entry: Optional[dict],
                            max_rarity: Optional[str] = None) -> Optional[str]:
    """Return an error string if ``entry`` exceeds ``max_rarity``, else None."""
    if not max_rarity:
        return None
    cap = str(max_rarity).strip().lower()
    if cap != "ultimate":
        raise ValueError(f"Unsupported max_rarity cap: {max_rarity!r}")

    k = str(kind or "").strip().lower()
    if k in ("bossbey", "bosscopy", "bossblade", "boss"):
        return "🔒 Boss Bey copies exceed the **Ultimate** tier limit and are Owner-only."

    if entry is None:
        return None
    rarity = str(entry.get("rarity") or "").strip()
    rarity_l = rarity.lower()
    name = str(entry.get("name") or entry.get("id") or "item")

    from utils.availability import is_owner_bound
    if is_owner_bound(entry):
        return f"🔒 **{name}** is owner-bound and cannot be issued by Staff."

    if k in ("blade", "bey", "beyblade"):
        allowed = BEY_RARITIES_UP_TO_ULTIMATE
    elif k in ("avatar", "avatarcard", "card", "bitbeast", "bit_beast", "bb"):
        from cogs.avatar.avatar_utils import AVATARS_UP_TO_ULTIMATE
        allowed = AVATARS_UP_TO_ULTIMATE
    else:
        return None

    if rarity_l not in allowed:
        return (f"🔒 **{name}** is **{rarity or 'restricted'}** tier — "
                f"Staff access is capped at **Ultimate**.")
    return None


def _blank() -> dict:
    return {"codes": {}}


def _load() -> dict:
    data = load(REDEEM_PATH, _blank)
    data.setdefault("codes", {})
    return data


# ── Reward spec parsing ───────────────────────────────────────────────────────

def _parse_card_reward(value: str, *, kind: str, cards: list[dict],
                       item_label: str, hint: str,
                       max_rarity: Optional[str] = None) -> tuple[Optional[dict], Optional[str]]:
    """Parse `<name_or_id>[@level][#stars]` for avatar and bitbeast rewards."""
    from cogs.avatar import avatar_config as C
    stars, level = 1, 1
    if "#" in value:
        value, raw = value.rsplit("#", 1)
        if not raw.isdigit() or not 1 <= int(raw) <= C.MAX_STARS:
            return None, f"{item_label} stars must be from 1 to {C.MAX_STARS}."
        stars = int(raw)
    if "@" in value:
        value, raw = value.rsplit("@", 1)
        if not raw.isdigit() or not 1 <= int(raw) <= C.MAX_CARD_LEVEL:
            return None, f"{item_label} level must be from 1 to {C.MAX_CARD_LEVEL}."
        level = int(raw)
    value = value.strip()
    if not value:
        return None, f"Enter a {item_label.lower()} name or ID. {hint}"
    vl = value.lower()
    exact = [a for a in cards if a["id"].lower() == vl or a["name"].lower() == vl]
    hits = exact or [a for a in cards if vl in a["name"].lower()]
    if not hits:
        return None, f"No {item_label.lower()} matching **{value}**. {hint}"
    if len(hits) > 1:
        shown = ", ".join(f"**{a['name']}**" for a in hits[:8])
        more = f" …and {len(hits) - 8} more" if len(hits) > 8 else ""
        return None, (f"**{value}** matches {len(hits)} {item_label.lower()}s: {shown}{more}. "
                      f"Use the full name or the id.")
    av = hits[0]
    cap_err = check_reward_rarity_cap(kind, av, max_rarity)
    if cap_err:
        return None, cap_err
    return {"kind": kind, "value": av["id"], "label": av["name"],
            "level": level, "stars": stars}, None


def bey_quantity(raw=1) -> int:
    """Bound and validate quantity before int conversion (including saved codes)."""
    if isinstance(raw, bool):
        raise ValueError("Bey quantity must be from 1 to 2,000.")
    text = str(raw).strip()
    if not text.isascii() or not text.isdecimal() or len(text) > 4:
        raise ValueError("Bey quantity must be from 1 to 2,000.")
    quantity = int(text)
    if not 1 <= quantity <= MAX_BEY_REWARD_QUANTITY:
        raise ValueError("Bey quantity must be from 1 to 2,000.")
    return quantity


def validate_bey_quantities(rewards, *, allow_bulk=True) -> int:
    total = 0
    for reward in rewards:
        if reward.get("kind") != "blade":
            if "quantity" in reward:
                raise ValueError("Quantity is only supported for normal Beyblade rewards.")
            continue
        count = bey_quantity(reward.get("quantity", 1))
        if count > 1 and not allow_bulk:
            raise ValueError("Bulk Beyblade rewards are available only through /admin.")
        total += count
        if total > MAX_BEY_REWARD_QUANTITY:
            raise ValueError("A code can grant at most 2,000 Beyblades per redemption.")
    return total


def validate_new_blader_gifts(rewards: list[dict], *, allow_new_blader_gifts: bool) -> None:
    """Only admin-issued codes may mint new Burst/Evolution/Turbo Blader rewards.

    Existing Bladers and ordinary staff gift-code rewards remain unchanged.
    Validate both parsed and already-prepared reward lists before minting.
    """
    if allow_new_blader_gifts:
        return
    from cogs.avatar import avatar_engine
    for reward in rewards:
        if reward.get("kind") not in ("avatar", "bitbeast"):
            continue
        card = avatar_engine.get_avatar(reward.get("value"))
        if card and card.get("rarity") == "Blader" and card.get("burst_season") in (1, 2, 3):
            raise ValueError("New Burst Blader gifts are available only through /admin.")


def validate_corruption_rewards(rewards, *, allow_corruption, recipient=None):
    """Protect both saved and already-prepared gifts, not only text/UI inputs."""
    from utils import corruption_awards as CA
    from utils.character_registry import REGISTRY
    for reward in rewards:
        if not ("corruption" in reward or "corruption_boost" in reward):
            continue
        if not allow_corruption or reward.get("kind") != "blade":
            raise ValueError("Corruption rewards are available only through /admin.")
        form = CA.validate(REGISTRY.find_bey(reward.get("value", "")),
                           reward.get("corruption"), recipient=recipient)
        if not form:
            raise ValueError("Invalid Corruption reward; a form is required.")
        if "corruption_boost" in reward and reward["corruption_boost"] is None:
            raise ValueError("Invalid Corruption Boost level.")
        CA.validate_boost(form, reward.get("corruption_boost"))


def parse_rewards(spec: str, *,
                  max_rarity: Optional[str] = None,
                  allow_corruption: bool = False,
                  allow_new_blader_gifts: bool = False) -> tuple[Optional[list[dict]], Optional[str]]:
    """'coins:5000,blade:Dranzer' -> [{'kind':..,'value':..}] or (None, error)."""
    rewards = []
    for part in (spec or "").split(","):
        part = part.strip()
        if not part:
            continue
        if ":" not in part:
            return None, f"`{part}` should look like `kind:value`."
        kind, _, value = part.partition(":")
        kind, value = kind.strip().lower(), value.strip()

        if kind in ("coins", "beycoins", "coin", "casino", "casinocoins", "cc"):
            if not value.isdigit() or int(value) <= 0:
                return None, f"`{part}` needs a positive amount."
            if int(value) > MAX_REWARD_AMOUNT:
                return None, (f"`{part}` is above the {MAX_REWARD_AMOUNT:,} cap — "
                              f"check for a stray zero.")
            rewards.append({
                "kind": "coins" if kind in ("coins", "beycoins", "coin") else "casino",
                "value": int(value),
            })
        elif kind in ("blade", "bey", "beyblade"):
            from utils import corruption_awards as CA
            corruption = None
            boost = None
            quantity = 1
            if "*" in value:
                value, raw_quantity = value.rsplit("*", 1)
                try:
                    quantity = bey_quantity(raw_quantity)
                except ValueError as exc:
                    return None, str(exc)
                if quantity > 1 and (not allow_corruption or max_rarity):
                    return None, "🔒 Bulk Beyblade rewards are available only through /admin."
            if "#" in value:
                if not allow_corruption or max_rarity:
                    return None, "🔒 Corruption rewards are available only through /admin."
                value, raw = value.rsplit("#", 1)
                raw_form, sep, raw_boost = raw.partition("~")
                try:
                    corruption = CA.selection(raw_form)
                    if sep:
                        boost = CA.validate_boost(corruption, raw_boost)
                except ValueError as exc:
                    return None, str(exc)
            elif "~" in value:
                return None, "Choose a Corruption form before setting its Boost level."
            # Optional starting level: blade:Dranzer@75. Keeping @ out of the
            # Bey name makes old code specs fully backwards compatible.
            blade_value, sep, level_text = value.rpartition("@")
            level = 1
            if sep:
                if not level_text.isdigit() or not 1 <= int(level_text) <= 100:
                    return None, f"`{part}` level must be from 1 to 100."
                value, level = blade_value.strip(), int(level_text)
            from utils.character_registry import REGISTRY
            blade = (REGISTRY.find_bey(value) or fuzzy_find_beyblade(value)) if value.strip() else None
            if blade is None:
                return None, f"No Beyblade matching **{value}**."
            cap_err = check_reward_rarity_cap("blade", blade, max_rarity)
            if cap_err:
                return None, cap_err
            reward = {"kind": "blade", "value": blade["name"], "level": level}
            if quantity != 1:
                reward["quantity"] = quantity
            if corruption:
                try:
                    reward["corruption"] = CA.validate(blade, corruption)
                    if boost is not None:
                        reward["corruption_boost"] = boost
                except ValueError as exc:
                    return None, str(exc)
            rewards.append(reward)
        elif kind in ("premium", "pass"):
            key = value.lower()
            if key not in casino_premium.PACKS:
                return None, ("Premium must be one of: "
                              + ", ".join(f"`{k}`" for k in casino_premium.PACKS))
            rewards.append({"kind": "premium", "value": key})
        elif kind in ("avatar", "avatarcard", "card"):
            # avatar:Tyson@5#8 means card level 5, 8 stars. Legacy names
            # without suffixes still grant level 1, 1 star.
            from cogs.avatar import avatar_engine
            cards = avatar_engine.get_all_avatars()
            reward, err = _parse_card_reward(
                value, kind="avatar", cards=cards,
                item_label="Avatar", hint="`;avatars` lists them.",
                max_rarity=max_rarity,
            )
            if err:
                return None, err
            rewards.append(reward)
        elif kind in ("bitbeast", "bit_beast", "bb"):
            from cogs.avatar import avatar_engine
            from cogs.avatar.avatar_utils import is_bit_beast
            cards = [a for a in avatar_engine.get_all_avatars() if is_bit_beast(a)]
            names = ", ".join(a["name"] for a in cards[:8])
            hint = f"Try: {names}." if cards else "No Bit Beasts are loaded."
            reward, err = _parse_card_reward(
                value, kind="bitbeast", cards=cards,
                item_label="Bit Beast", hint=hint,
                max_rarity=max_rarity,
            )
            if err:
                return None, err
            rewards.append(reward)
        elif kind in ("bossbey", "bosscopy", "bossblade", "boss"):
            cap_err = check_reward_rarity_cap("bossbey", None, max_rarity)
            if cap_err:
                return None, cap_err
            # boss beys are deliberately absent from beyblades.json (see
            # boss_info.py), so they can't go through the `blade:` path above
            # — this is the only route a code has onto one. `value` may carry
            # an optional grade after a second colon: `bossbey:Argus:Perfect`.
            from cogs.battle.boss import boss_copy as bcopy
            from cogs.battle.boss import boss_info as binfo
            name_part, _, grade_part = value.partition(":")
            name_l = name_part.strip().lower()
            matches = [k for k, prof in binfo.REGISTRY.items()
                      if name_l == k or name_l in prof["name"].lower()]
            if not matches:
                # `.name` carries an " org" suffix internally (the marker that
                # distinguishes the real blade from a copy — see boss_info.py) —
                # stripped here same as roll_copy() strips it for a copy's own
                # display name, so the error doesn't leak the internal marker.
                names = ", ".join(p["name"].replace(" org", "").strip()
                                  for p in binfo.REGISTRY.values())
                return None, f"No boss bey matching **{name_part}**. Try: {names}."
            if len(matches) > 1:
                return None, (f"**{name_part}** matches more than one boss bey: "
                              f"{', '.join(matches)}.")
            boss_key = matches[0]
            grade = None
            if grade_part.strip():
                g = grade_part.strip().title()
                if g not in bcopy.GRADE_ORDER:
                    return None, ("Grade must be one of: "
                                  + ", ".join(bcopy.GRADE_ORDER))
                grade = g
            rewards.append({"kind": "bossbey", "value": boss_key, "grade": grade})
        elif kind in ("snowflakes", "snowflake", "sf"):
            from cogs.events import christmas_core as xmas_core
            if not value.isdigit() or int(value) <= 0:
                return None, f"`{part}` needs a positive amount."
            if int(value) > xmas_core.MAX_EVENT_CODE_SNOWFLAKES:
                return None, (
                    f"`{part}` is above the {xmas_core.MAX_EVENT_CODE_SNOWFLAKES:,} "
                    f"Snowflake code cap."
                )
            rewards.append({"kind": "snowflakes", "value": int(value)})
        elif kind in ("presents", "present", "giftbox", "box"):
            from cogs.events import christmas_core as xmas_core
            if not value.isdigit() or int(value) <= 0:
                return None, f"`{part}` needs a positive amount."
            if int(value) > xmas_core.MAX_EVENT_CODE_PRESENTS:
                return None, (
                    f"`{part}` is above the {xmas_core.MAX_EVENT_CODE_PRESENTS:,} "
                    f"Present Box code cap."
                )
            rewards.append({"kind": "presents", "value": int(value)})
        else:
            return None, f"Unknown reward type `{kind}`."

    if not rewards:
        return None, "No rewards given."
    try:
        validate_bey_quantities(rewards, allow_bulk=allow_corruption and not max_rarity)
        validate_new_blader_gifts(rewards, allow_new_blader_gifts=allow_new_blader_gifts and not max_rarity)
    except ValueError as exc:
        return None, str(exc)
    return rewards, None


def describe(rewards: list[dict]) -> str:
    bits = []
    for r in rewards:
        if r["kind"] == "coins":
            bits.append(f"🪙 {r['value']:,} Beycoins")
        elif r["kind"] == "casino":
            bits.append(f"🎰 {r['value']:,} casino coins")
        elif r["kind"] == "snowflakes":
            bits.append(f"❄️ {r['value']:,} Snowflakes")
        elif r["kind"] == "presents":
            bits.append(f"🎁 {r['value']:,} Mystery Present Box(es)")
        elif r["kind"] == "blade":
            level = max(1, min(100, int(r.get("level", 1) or 1)))
            from utils import corruption_awards as CA
            form = f" · {CA.label(r['corruption'])}" if r.get("corruption") else ""
            if r.get("corruption"):
                try:
                    boost = CA.validate_boost(r["corruption"], r.get("corruption_boost"))
                    if boost:
                        form += f" · {CA.boost_label(boost)}"
                except ValueError:
                    form += " · Invalid Boost"
            count = bey_quantity(r.get("quantity", 1))
            copies = f" ×{count:,}" if count > 1 else ""
            bits.append(f"🌀 **{r['value']}**{copies} (Lv.{level}{form})")
        elif r["kind"] == "premium":
            bits.append(f"👑 {casino_premium.PACKS[r['value']]['display']} pass")
        elif r["kind"] == "avatar":
            bits.append(f"🖼️ **{r.get('label', r['value'])}** (Lv.{r.get('level', 1)} · {r.get('stars', 1)}★)")
        elif r["kind"] == "bitbeast":
            bits.append(f"🐉 **{r.get('label', r['value'])}** (Bit Beast · Lv.{r.get('level', 1)} · {r.get('stars', 1)}★)")
        elif r["kind"] == "bossbey":
            grade = f" ({r['grade']})" if r.get("grade") else ""
            bits.append(f"👹 **{r['value'].title()}** boss copy{grade}")
    return " · ".join(bits)


class BeyRewardRefused(ValueError):
    """A Bey batch was refused before any part of this claim was committed."""


async def _grant_bey_batch(user_id, rewards, *, allow_corruption):
    """Grant all official Beys in one profile transaction; no partial batch.

    Reconcile once after the entire append rather than once per physical copy.
    Existing per-species XP, equipped copies, default parts and Corruption
    instance identity are preserved.
    """
    from utils import bey_levels as BL, corruption_awards as CA
    from utils.bey_components import reconcile
    from utils.character_registry import REGISTRY
    from utils.database import bump_shop_rewards_revision
    from utils.inventory import free

    try:
        total = validate_bey_quantities(rewards)
        validate_corruption_rewards(rewards, allow_corruption=allow_corruption, recipient=user_id)
        batches = []
        for index, r in enumerate(rewards):
            if r["kind"] != "blade":
                continue
            count = bey_quantity(r.get("quantity", 1))
            level = max(1, min(100, int(r.get("level", 1) or 1)))
            form = None
            blade = REGISTRY.find_bey(r["value"])
            if not blade:
                raise ValueError(f"That Beyblade ({r['value']}) is no longer available.")
            if "corruption" in r:
                if not allow_corruption:
                    raise ValueError("That Corruption reward was not authorized.")
                form = CA.validate(blade, r["corruption"], recipient=user_id)
                if not form:
                    raise ValueError("Invalid Corruption reward.")
            batches.append((index, blade, count, level, form, r.get("corruption_boost")))
    except (ValueError, TypeError) as exc:
        raise BeyRewardRefused(str(exc)) from exc
    if not batches:
        return {}

    def apply(profile):
        if free(profile) < total:
            raise BeyRewardRefused(
                f"This code needs {total:,} free Bey slots; you have {free(profile):,}. "
                "Use `;beyslots` or free up space and redeem again. Your code was not used.")
        inventory = profile.setdefault("inventory", [])
        first = len(inventory)
        for _, blade, count, level, _, _boost in batches:
            name = blade["name"]
            inventory.extend([name] * count)
            if profile.get("active_beyblade") is None:
                profile["active_beyblade"] = name
            progress = BL.entry_for(profile, name)
            progress["xp"] = max(int(progress.get("xp", 0) or 0), BL.xp_for_level(level))
        reconcile(profile)
        cursor = first
        lines = {}
        for index, blade, count, level, form, boost in batches:
            name = blade["name"]
            entries = profile["bey_instances"][cursor:cursor + count]
            if len(entries) != count or any(entry["name"] != name for entry in entries):
                raise BeyRewardRefused("Could not identify every new Bey copy. No reward was claimed.")
            if form:
                try:
                    CA.validate(blade, form, recipient=user_id)
                    for entry in entries:
                        CA.apply_award_to_new_instance(profile, entry["instance_id"], blade, form, boost=boost)
                except ValueError as exc:
                    raise BeyRewardRefused(str(exc)) from exc
            cursor += count
            suffix = f" · {CA.label(form)}" if form else ""
            if form and (boost_level := CA.validate_boost(form, boost)):
                suffix += f" · {CA.boost_label(boost_level)}"
            copies = f" ×{count:,}" if count > 1 else ""
            lines[index] = f"🌀 **{name}**{copies} (Lv.{level}{suffix}) added to your collection"
        bump_shop_rewards_revision(profile)
        return lines

    return await mutate_user(user_id, apply)


async def grant(user_id: int, rewards: list[dict], *, source=None, channel_id=None,
                allow_corruption: bool = False) -> list[str]:
    """Apply rewards. Returns human-readable lines of what landed."""
    # Capacity refusal occurs before any other reward or wallet mutation.
    bey_lines = await _grant_bey_batch(user_id, rewards, allow_corruption=allow_corruption)
    got = []
    # Coins are accumulated as a delta and applied at the end through
    # `mutate_user`, NOT held as a profile snapshot. A snapshot taken here
    # would be written back below AFTER `add_beyblade_to_inventory` has
    # already written the inventory under the user lock — silently erasing
    # any blade from a code that grants coins and a blade together.
    coin_delta = 0

    for reward_index, r in enumerate(rewards):
        if r["kind"] == "coins":
            coin_delta += int(r["value"])
            got.append(f"🪙 **+{r['value']:,}** Beycoins")
        elif r["kind"] == "casino":
            await casino_wallet.credit(user_id, r["value"])
            got.append(f"🎰 **+{r['value']:,}** casino coins")
        elif r["kind"] == "snowflakes":
            from cogs.events import christmas_core as xmas_core
            val = int(r["value"])
            await mutate_user(user_id, lambda p, v=val: xmas_core.grant_snowflakes(p, v, capped=False))
            got.append(f"❄️ **+{val:,}** Snowflakes")
        elif r["kind"] == "presents":
            from cogs.events import christmas_core as xmas_core
            val = int(r["value"])
            await mutate_user(user_id, lambda p, v=val: xmas_core.grant_presents(p, v))
            got.append(f"🎁 **+{val:,}** Mystery Present Box(es)")
        elif r["kind"] == "blade":
            got.append(bey_lines[reward_index])
        elif r["kind"] == "premium":
            try:
                await casino_premium.grant_premium(user_id, r["value"])
                got.append(f"👑 {casino_premium.PACKS[r['value']]['display']} pass activated")
            except Exception:
                got.append("👑 premium pass could not be applied — tell an admin")
        elif r["kind"] in ("avatar", "bitbeast"):
            label = r.get("label", r["value"])
            emoji = "🐉" if r["kind"] == "bitbeast" else "🖼️"
            from cogs.avatar.avatar_rewards import enqueue
            await mutate_user(user_id, lambda p: enqueue(p, r['value'],
                reward_id=f'code:{source}:{reward_index}' if source else None, channel_id=channel_id,
                level=r.get('level', 1), stars=r.get('stars', 1)))
            got.append(f"{emoji} **{label}** (Lv.{r.get('level', 1)} · {r.get('stars', 1)}★) — Keep/Sell decision pending (`;avatarrewards`)")
        elif r["kind"] == "bossbey":
            from cogs.battle.boss import boss_copy as bcopy
            from cogs.battle.boss import boss_info as binfo
            prof = binfo.REGISTRY.get(r["value"])
            if prof is None:
                got.append("👹 boss copy could not be granted — that boss no longer exists")
            else:
                rolled = bcopy.roll_copy(prof, forced_grade=r.get("grade"))
                await bcopy.add_copy(user_id, rolled)
                got.append(f"👹 **{rolled['name']}** ({rolled['grade']}) boss copy added")

    if coin_delta:
        await mutate_user(user_id,
                    lambda prof: prof.__setitem__(
                        "coins", int(prof.get("coins", 0) or 0) + coin_delta))
    return got


def create_code(rewards: list[dict], uses: int, days: int, note: str,
                created_by: int, *, allow_corruption: bool = False,
                allow_new_blader_gifts: bool = False) -> tuple[str, dict]:
    """Mint a code from an already-validated reward list. Returns (key, entry).

    The one place that actually writes a new code, so the typed `;code
    create coins:5000 blade:Dranzer` path and the picker in
    `cogs/codes/builder.py` mint identically-shaped entries — neither can
    drift from the other because there is only one implementation.
    """
    from types import SimpleNamespace
    from cogs.admin.actions import is_owner
    owner = is_owner(SimpleNamespace(id=created_by))
    admin_award = allow_corruption and owner
    validate_bey_quantities(rewards, allow_bulk=admin_award)
    validate_new_blader_gifts(rewards, allow_new_blader_gifts=allow_new_blader_gifts and owner)
    corruption_rewards = [r for r in rewards if "corruption" in r or "corruption_boost" in r]
    validate_corruption_rewards(rewards, allow_corruption=admin_award)
    key = normalise(make_code("BEY"))
    with redeem_lock:
        data = _load()
        while key in data["codes"]:
            key = normalise(make_code("BEY"))
        entry = {
            "rewards": rewards, "max_uses": uses,
            "expires": (time.time() + days * 86400) if days else 0,
            "created_at": time.time(), "created_by": created_by,
            "claimed_by": {}, "note": note, "revoked": False,
            "display": _pretty(key),
        }
        if corruption_rewards:
            entry["corruption_authorized"] = True
        data["codes"][key] = entry
        save(REDEEM_PATH, data)
    return key, entry


# ── Cog ───────────────────────────────────────────────────────────────────────

class RedeemCog(commands.Cog, name="Codes"):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    # ── ;redeem ──────────────────────────────────────────────────────────────
    # NOTE: deliberately no ";code" alias. It used to be here, and it meant
    # ";code create coins:5000" hit this player command and answered
    # "that code isn't valid" instead of reaching the admin group below.
    @commands.command(name="redeem", aliases=["claimcode", "usecode"])
    async def redeem(self, ctx: commands.Context, code: str = None):
        """🎟️ Redeem a reward code."""
        if not code:
            return await ctx.send(
                "🎟️ Usage: `;redeem <code>`\n"
                "Lost your account instead? `;backup` and `;restore` handle that.")

        key = normalise(code)
        uid = str(ctx.author.id)

        # redeem_lock is a threading.Lock. Nothing may be awaited while it is
        # held — an await inside would park this coroutine with the lock still
        # taken, and the next redeem would block the whole event loop on it.
        # So: decide everything under the lock, then talk to Discord outside.
        error   = None
        rewards = None
        note    = ""
        corruption_authorized = False
        claim_time = None
        with redeem_lock:
            data  = _load()
            entry = data["codes"].get(key)

            if entry is None:
                error = "❌ That code isn't valid."
            elif entry.get("revoked"):
                error = "❌ That code has been revoked."
            elif entry.get("expires") and time.time() > entry["expires"]:
                error = "⏰ That code has expired."
            elif uid in entry.get("claimed_by", {}):
                error = "❌ You've already redeemed this code."
            elif entry.get("max_uses", 0) and \
                    len(entry.get("claimed_by", {})) >= entry["max_uses"]:
                error = "❌ That code has been fully claimed."
            else:
                # Reserve the slot inside the lock so two simultaneous redeems
                # can't both slip past the uses check.
                # Validate newly introduced Corruption rewards before consuming
                # the code slot (ineligible recipient, unavailable engine, etc.).
                corruption_authorized = entry.get("corruption_authorized") is True
                try:
                    validate_bey_quantities(entry["rewards"])
                    validate_corruption_rewards(entry["rewards"],
                        allow_corruption=corruption_authorized, recipient=ctx.author.id)
                except ValueError as exc:
                    error = f"❌ {exc}"
                if error is None:
                    claim_time = time.time()
                    entry.setdefault("claimed_by", {})[uid] = claim_time
                    save(REDEEM_PATH, data)
                    rewards = entry["rewards"]
                    note    = entry.get("note", "")

        if error:
            return await ctx.send(error)

        try:
            lines = await grant(ctx.author.id, rewards, source=code, channel_id=ctx.channel.id,
                                allow_corruption=corruption_authorized)
        except BeyRewardRefused as exc:
            # Only this specific pre-commit refusal permits a retry. Never
            # release a reservation after an uncertain DB write or other rewards.
            with redeem_lock:
                data = _load()
                current = data["codes"].get(key)
                claims = current.get("claimed_by", {}) if current else {}
                if claims.get(uid) == claim_time:
                    claims.pop(uid, None)
                    save(REDEEM_PATH, data)
            return await ctx.send(f"❌ {exc}")

        e = discord.Embed(
            title="🎟️  Code Redeemed!",
            description="\n".join(lines) or "Nothing to grant.",
            color=0x2ecc71,
        )
        if note:
            e.set_footer(text=note)
        await ctx.send(f"{ctx.author.mention}", embed=e)

    # ── admin code management moved to /admin → 🎟️ Codes (v1.13) ─────────
    #
    # `;codeadmin create/list/revoke` lived here, each subcommand carrying
    # its own hand-rolled `ctx.author.id != MASTER_ID` check. The logic did
    # not move: `cogs/admin/actions.py` calls `parse_rewards`, `describe`,
    # `_load` and `_pretty` from this module, so there is still exactly one
    # implementation of what a redeem code is.


def _pretty(key: str) -> str:
    """BEYM9R5JQH8US9Q -> BEY-M9R5-JQH8-US9Q"""
    if key.startswith("BEY") and len(key) == 15:
        rest = key[3:]
        return "BEY-" + "-".join(rest[i:i + 4] for i in range(0, 12, 4))
    return key


async def setup(bot: commands.Bot):
    await bot.add_cog(RedeemCog(bot))
    from .backup import BackupCog
    await bot.add_cog(BackupCog(bot))
