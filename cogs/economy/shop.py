"""
cogs/shop.py
------------
Parts shop — buy performance parts with coins earned from battles.
Beyblades are NOT sold in the shop; obtain them through battles and spawns.

Commands
--------
  ;shop           — browse parts for sale
  ;buy <part>     — purchase a part by name
  ;sell <part>    — sell a part for 50% back
  ;coins [@user]  — check coin balance
  ;daily          — claim daily coin reward (4h cooldown)
"""

from __future__ import annotations

import asyncio
import copy
import time
import json
import logging
import random
from collections import OrderedDict
from weakref import WeakValueDictionary
from datetime import datetime, timezone, timedelta

import discord
from discord.ext import commands
from discord import ui

from utils.database import (
    get_user, update_user, load_beyblades, mutate_user, mutate_users,
    bump_shop_rewards_revision, load_projected_profiles,
)
from utils.availability import obtainable
from utils.embeds import RARITY_EMOJIS
from utils import marketplace_guard as MG

logger = logging.getLogger("beyblade_bot.shop")

# ── Config ────────────────────────────────────────────────────────────────────
DAILY_REWARD_MIN = 2000
DAILY_REWARD_MAX = 10000
DAILY_COOLDOWN_H = 4
SELL_RATIO       = 0.5

# ── Quick-sell payouts by rarity ──────────────────────────────────────────────
# Instant sell a Bey for a flat coin amount based on rarity.
# Lower than marketplace value — convenience costs.
BEY_QUICKSELL_VALUE: dict[str, int] = {
    "Common":    250,
    "Rare":      600,
    "Epic":      1_500,
    "Legendary": 4_000,
    "Mythic":    10_000,
    "Ultimate":  20_000,
}

# Rarities that cannot be quick-sold at all
BEY_QUICKSELL_BLOCKED: set[str] = {"Exclusive"}


# ── Parts catalog ─────────────────────────────────────────────────────────────
# Each part has a "type": "ring" | "disk" | "driver"
# One slot per type — 3 equipped parts max (matching real Beyblade anatomy).
#
# Schema:
#   stat         — the primary stat boosted
#   bonus        — how much it adds to that stat
#   penalty_stat — optional stat that is REDUCED (omit for no penalty)
#   penalty      — how much is subtracted from penalty_stat (omit for no penalty)
#   penalties    — optional {stat: amount} for a part that reduces MORE THAN
#                  ONE stat, which the singular pair above cannot express.
#                  Both forms are merged by `part_penalties`.
#
# Design rule: if bonus >= 20, there is always a penalty. Parts with bonus < 20
# are pure upgrades; parts with bonus 20-30 carry a moderate penalty; bonus 30+
# carries a heavy penalty. This gives players meaningful build choices.
#
# The rule holds above 40 too, just steeply: the one part in the 100+ band
# (Ragnarok Core) pays for it with two penalties and a price seventeen times
# the next most expensive part. Nothing should sit between 40 and 100 — that
# gap is what keeps the ordinary catalog readable.
from utils.character_registry import load_parts, REGISTRY

# Legacy Rings remain frame accessories; Disk/Driver definitions live in JSON.
PARTS_CATALOG: list[dict] = sorted(load_parts(shop_only=True) + [
    {
        "name": "Flugel Wing",
        "type": "ring",
        "price": 600,
        "stat": "defense",
        "bonus": 8,
        "desc": "Wing blade — deflects attacks gracefully.",
        "_registry_order": 34
    },
    {
        "name": "Keel Ring",
        "type": "ring",
        "price": 700,
        "stat": "defense",
        "bonus": 10,
        "desc": "Low-profile ring — resists upper attacks.",
        "_registry_order": 35
    },
    {
        "name": "Slash Ring",
        "type": "ring",
        "price": 650,
        "stat": "attack",
        "bonus": 9,
        "desc": "Angled blades — scrapes opponents on contact.",
        "_registry_order": 36
    },
    {
        "name": "Spin Ring",
        "type": "ring",
        "price": 700,
        "stat": "stamina",
        "bonus": 9,
        "desc": "Smooth ring — reduces air resistance.",
        "_registry_order": 37
    },
    {
        "name": "Impact Ring",
        "type": "ring",
        "price": 750,
        "stat": "attack",
        "bonus": 10,
        "desc": "Spoked ring — delivers concentrated hits.",
        "_registry_order": 38
    },
    {
        "name": "Prominence Ring",
        "type": "ring",
        "price": 1100,
        "stat": "attack",
        "bonus": 18,
        "desc": "Prominent blades — massive contact power.",
        "penalty_stat": "defense",
        "penalty": 10,
        "_registry_order": 39
    },
    {
        "name": "Belial Nexus Ring",
        "type": "ring",
        "price": 1500,
        "stat": "defense",
        "bonus": 20,
        "desc": "Layered armor ring — legendary defense.",
        "penalty_stat": "attack",
        "penalty": 12,
        "_registry_order": 40
    },
    {
        "name": "Tempest Ring",
        "type": "ring",
        "price": 1200,
        "stat": "attack",
        "bonus": 20,
        "desc": "Storm blade ring — punishes defense types.",
        "penalty_stat": "stamina",
        "penalty": 14,
        "_registry_order": 41
    },
    {
        "name": "Fortress Ring",
        "type": "ring",
        "price": 1300,
        "stat": "defense",
        "bonus": 22,
        "desc": "Castle-wall ring — extreme impact absorption.",
        "penalty_stat": "attack",
        "penalty": 14,
        "_registry_order": 42
    },
    {
        "name": "Spiral Ring",
        "type": "ring",
        "price": 1100,
        "stat": "stamina",
        "bonus": 18,
        "desc": "Helical ring — converts spin to endurance.",
        "penalty_stat": "attack",
        "penalty": 10,
        "_registry_order": 43
    },
    {
        "name": "Pulse Ring",
        "type": "ring",
        "price": 1250,
        "stat": "stamina",
        "bonus": 20,
        "desc": "Resonance ring — stabilises spin frequency.",
        "penalty_stat": "defense",
        "penalty": 12,
        "_registry_order": 44
    },
    {
        "name": "Dragon God Ring",
        "type": "ring",
        "price": 2000,
        "stat": "attack",
        "bonus": 32,
        "desc": "Fang-edged ring — divine destruction.",
        "penalty_stat": "defense",
        "penalty": 26,
        "_registry_order": 45
    },
    {
        "name": "Valkyrie Claw Ring",
        "type": "ring",
        "price": 2100,
        "stat": "attack",
        "bonus": 30,
        "desc": "Claw tips — rips through defenses.",
        "penalty_stat": "stamina",
        "penalty": 22,
        "_registry_order": 46
    },
    {
        "name": "Aegis Shield Ring",
        "type": "ring",
        "price": 2200,
        "stat": "defense",
        "bonus": 35,
        "desc": "Mythic shield ring — blocks almost anything.",
        "penalty_stat": "attack",
        "penalty": 28,
        "_registry_order": 47
    },
    {
        "name": "Phantom Veil Ring",
        "type": "ring",
        "price": 2400,
        "stat": "stamina",
        "bonus": 35,
        "desc": "Ghostly ring — infinite endurance at a cost.",
        "penalty_stat": "defense",
        "penalty": 25,
        "_registry_order": 48
    },
    {
        "name": "Omega Blaze Ring",
        "type": "ring",
        "price": 2600,
        "stat": "attack",
        "bonus": 40,
        "desc": "Blazing omega tips — unstoppable raw power.",
        "penalty_stat": "stamina",
        "penalty": 32,
        "_registry_order": 49
    }
], key=lambda part: part["_registry_order"])

PART_TYPE_EMOJI = {"ring": "💍", "disk": "🪨", "driver": "⚙️"}
PART_TYPE_LABEL = {"ring": "Ring", "disk": "Disk", "driver": "Driver"}
MAX_EQUIPPED_PER_TYPE = 1   # 1 ring + 1 disk + 1 driver = 3 slots total

# Shop-exclusive Beys. These are never part of wild/booster acquisition.
BEY_SHOP_CATALOG: dict[str, dict] = {
    "epsilon": {"name": "Epsilon", "price": 45_000},
}


def apply_bey_purchase(profile: dict, bey_name: str) -> dict:
    """Atomically charge Beycoins and grant one shop-exclusive Bey."""
    from utils import inventory as INV
    from utils import bey_levels as BL

    item = BEY_SHOP_CATALOG.get(str(bey_name).lower())
    if not item:
        raise PurchaseError(f"**{bey_name}** isn't a shop Bey.")

    INV.require_room(profile, 1, item["name"])
    coins = int(profile.get("coins", 0) or 0)
    price = int(item["price"])
    if coins < price:
        raise PurchaseError(
            f"**{item['name']}** costs 🪙 **{price:,}** — you have "
            f"**{coins:,}**, short by **{price - coins:,}**.")

    profile["coins"] = coins - price
    profile.setdefault("inventory", []).append(item["name"])
    BL.entry_for(profile, item["name"])
    return {"bey": item["name"], "spent": price, "coins": profile["coins"]}


class PurchaseError(Exception):
    """A refused purchase, carrying the player-facing reason.

    Raised from inside `database.mutate_user`, where raising abandons the whole
    read-modify-write — so a refusal can never take the coins without handing
    over the goods, and never the reverse.
    """


def apply_part_purchase(profile: dict, part_name: str) -> dict:
    """Deduct the price and grant the part, in one mutation.

    Call this INSIDE `database.mutate_user`. The balance is re-read under the
    lock rather than trusted from whatever a shop card printed ninety seconds
    ago — the four rules are spelled out in `cogs/avatar/avatar_upgrade.py`,
    and this is the shop's copy of them.
    """
    from utils.character_registry import REGISTRY
    definition = REGISTRY.part(part_name)
    if definition and (definition.get("source") == "beyblade_default" or definition.get("shop_available") is False):
        raise PurchaseError("Bundled default parts cannot be purchased.")
    part = _parts_by_name().get(str(part_name).lower())
    if not part:
        raise PurchaseError(f"**{part_name}** isn't in the shop. Try `;shop`.")

    owned = profile.get("parts", []) or []
    if any(str(p).lower() == part["name"].lower() for p in owned):
        raise PurchaseError(f"You already own **{part['name']}**.")

    coins = int(profile.get("coins", 0) or 0)
    price = int(part["price"])
    if coins < price:
        raise PurchaseError(
            f"**{part['name']}** costs 🪙 **{price:,}** — you have "
            f"**{coins:,}**, short by **{price - coins:,}**.")

    profile["coins"] = coins - price
    profile.setdefault("parts", []).append(part["name"])
    return {"part": part["name"], "spent": price, "coins": profile["coins"]}


def part_penalties(part: dict) -> dict[str, int]:
    """Every stat this part REDUCES, as {stat: positive amount}.

    Two shapes are supported. The original one is a single
    `penalty_stat` + `penalty` pair, which is what all fifty shipped parts
    use. The newer `penalties` dict carries more than one, because a part
    cannot express "-50 Defence AND -120 Stamina" in a single pair.

    Both forms are merged rather than one overriding the other, so a part may
    carry either or both without a reader having to know which.
    """
    out: dict[str, int] = {}
    ps = part.get("penalty_stat")
    pv = int(part.get("penalty", 0) or 0)
    if ps and pv:
        out[ps] = out.get(ps, 0) + pv
    for stat, amount in (part.get("penalties") or {}).items():
        amount = int(amount or 0)
        if stat and amount:
            out[stat] = out.get(stat, 0) + amount
    return out


def part_effect_line(part: dict) -> str:
    """The one-line stat summary shown wherever a part is listed for sale.

    THE BUG THIS REPLACES: there were two renderers. `;partsbrowse` printed the
    bonus AND the penalty; `;shop` — the one players actually open — printed
    only the bonus. So the Omega Blaze Ring advertised as "(+40 Attack)" with
    its -32 Stamina invisible, and every one of the fifty parts with a
    downside was sold dishonestly on the main shop. One formatter now, used by
    both, so they cannot drift apart again.
    """
    bonus = f"**+{part['bonus']} {part['stat'].capitalize()}**"
    pens = part_penalties(part)
    if not pens:
        return bonus
    return bonus + "  " + " ".join(
        f"`−{amt} {stat.capitalize()}`" for stat, amt in pens.items())


def get_part_stat_deltas(equipped_part_names: list[str]) -> dict[str, int]:
    """
    Given a list of equipped part names, return the net stat deltas
    as {stat_name: delta} — positive or negative.

    Used by profile display AND by the battle engine to apply part effects.
    Example return: {"attack": +30, "stamina": -25, "defense": +20}
    """
    catalog = _parts_by_name()
    deltas: dict[str, int] = {}
    for name in equipped_part_names:
        part = catalog.get(name.lower())
        if not part:
            continue
        if "stats" in part:
            for stat, value in part["stats"].items():
                if value:
                    deltas[stat] = deltas.get(stat, 0) + value
            continue
        deltas[part["stat"]] = deltas.get(part["stat"], 0) + part["bonus"]
        for stat, amount in part_penalties(part).items():
            deltas[stat] = deltas.get(stat, 0) - amount
    return deltas

ITEMS_PER_PAGE = 6


def _parts_by_name() -> dict[str, dict]:
    return {p["name"].lower(): p for p in PARTS_CATALOG}


# ── Paginator view ────────────────────────────────────────────────────────────

class ShopView(ui.View):
    def __init__(self, pages: list[discord.Embed], author_id: int):
        super().__init__(timeout=60)
        self.pages     = pages
        self.page      = 0
        self.author_id = author_id
        self._refresh()

    def _refresh(self):
        self.prev_btn.disabled = self.page == 0
        self.next_btn.disabled = self.page >= len(self.pages) - 1

    async def interaction_check(self, i: discord.Interaction) -> bool:
        if i.user.id != self.author_id:
            await i.response.send_message("Only the command caller can browse pages.", ephemeral=True)
            return False
        return True

    @ui.button(label="◀ Prev", style=discord.ButtonStyle.secondary)
    async def prev_btn(self, i: discord.Interaction, _: ui.Button):
        self.page = max(0, self.page - 1)
        self._refresh()
        await i.response.edit_message(embed=self.pages[self.page], view=self)

    @ui.button(label="Next ▶", style=discord.ButtonStyle.secondary)
    async def next_btn(self, i: discord.Interaction, _: ui.Button):
        self.page = min(len(self.pages) - 1, self.page + 1)
        self._refresh()
        await i.response.edit_message(embed=self.pages[self.page], view=self)


# ══════════════════════════════════════════════════════════════════════════════
#  Shop Cog
# ══════════════════════════════════════════════════════════════════════════════

class ShopCog(commands.Cog, name="Shop"):
    """Buy and sell performance parts, and claim daily coins."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    # ── ;coins ────────────────────────────────────────────────────────────────
    # Retired: the unified card in cogs/economy/wallet_card.py owns ;bal,
    # ;balance and ;coins now, because it shows BOTH currencies. Keeping a
    # Beycoin-only version here would just shadow it.

    # ── ;daily ────────────────────────────────────────────────────────────────

    @commands.command(
        name="daily",
        help=f"Claim your daily coin reward. Resets every {DAILY_COOLDOWN_H} hours.",
        brief="Claim daily coins 🎁",
    )
    async def daily(self, ctx: commands.Context) -> None:
        def claim(profile):
            now = datetime.now(timezone.utc)
            last_s = profile.get("last_daily")
            if last_s:
                last = datetime.fromisoformat(last_s)
                # Handle legacy naive timestamps stored without tzinfo.
                if last.tzinfo is None:
                    last = last.replace(tzinfo=timezone.utc)
                diff = now - last
                if diff < timedelta(hours=DAILY_COOLDOWN_H):
                    remaining = timedelta(hours=DAILY_COOLDOWN_H) - diff
                    h, rem = divmod(int(remaining.total_seconds()), 3600)
                    m = rem // 60
                    return {"remaining": (h, m)}

            reward = random.randint(DAILY_REWARD_MIN, DAILY_REWARD_MAX)
            profile["coins"] = profile.get("coins", 0) + reward
            profile["last_daily"] = now.isoformat()
            bump_shop_rewards_revision(profile)
            return {"reward": reward, "coins": profile["coins"]}

        result = await mutate_user(ctx.author.id, claim)
        if "remaining" in result:
            h, m = result["remaining"]
            return await ctx.send(
                f"⏰ {ctx.author.mention}, you already claimed your reward!\n"
                f"Come back in **{h}h {m}m**."
            )

        embed = discord.Embed(
            title="🎁 Daily Reward!",
            description=(
                f"{ctx.author.mention} collected **{result['reward']:,} coins**!\n"
                f"💰 Balance: **{result['coins']:,} coins**"
            ),
            color=discord.Color.green(),
        )
        await ctx.send(embed=embed)

    # ── ;shop [parts] ─────────────────────────────────────────────────────────

    @commands.command(
        name="partsbrowse",
        aliases=["partshop"],
        hidden=True,
        help=(
            "Browse the parts shop.\n\n"
            "Tip: use `;shop parts` to view this from the main shop.\n\n"
            "Buy with `;buy <part name>`\n"
            "Note: Beyblades are NOT sold in the shop. Obtain them through battles and spawns!"
        ),
        brief="Browse the parts shop ⚙️",
    )
    async def parts_shop(self, ctx: commands.Context) -> None:
        await self._show_parts_shop(ctx)

    async def _show_parts_shop(self, ctx: commands.Context) -> None:
        chunks = [PARTS_CATALOG[i:i + ITEMS_PER_PAGE] for i in range(0, len(PARTS_CATALOG), ITEMS_PER_PAGE)]
        pages: list[discord.Embed] = []

        for idx, chunk in enumerate(chunks):
            embed = discord.Embed(
                title="⚙️ Parts Shop",
                description=(
                    "Upgrade your Beyblade with performance parts!\n"
                    "`;buy <part name>` to purchase\n"
                    "──────────────────────────────────────"
                ),
                color=discord.Color.teal(),
            )
            for part in chunk:
                ptype     = PART_TYPE_LABEL.get(part["type"], part["type"].title())
                emoji     = PART_TYPE_EMOJI.get(part["type"], "🔩")
                embed.add_field(
                    name=f"{emoji} {part['name']} [{ptype}] — **{part['price']:,} coins**",
                    value=f"{part['desc']}\n{part_effect_line(part)}",
                    inline=False,
                )
            embed.set_footer(text=f"Page {idx+1}/{len(chunks)} | `;daily` to earn more coins")
            pages.append(embed)

        await ctx.send(embed=pages[0], view=ShopView(pages, ctx.author.id))

    # ── ;buy <item> ───────────────────────────────────────────────────────────

    @commands.command(
        name="buy",
        help="Buy a part from the shop.\n\nExamples:\n  ;buy Destroy Driver\n  ;buy Bearing Driver\n\nNote: Beyblades cannot be purchased — obtain them through battles and spawns!",
        brief="Buy a part 🛍️",
    )
    async def buy(self, ctx: commands.Context, *, item_name: str) -> None:
        # Shop-exclusive Beys first.
        shop_bey = BEY_SHOP_CATALOG.get(item_name.lower().strip())
        if shop_bey:
            try:
                result = await mutate_user(
                    ctx.author.id,
                    lambda prof, n=shop_bey["name"]: apply_bey_purchase(prof, n))
            except PurchaseError as exc:
                return await ctx.send(f"❌ {exc}")
            except Exception as exc:
                from utils.inventory import InventoryFull
                if isinstance(exc, InventoryFull):
                    return await ctx.send(f"❌ {exc}")
                raise
            return await ctx.send(
                f"✅ Bought **{result['bey']}** for "
                f"**{result['spent']:,} coins**!\n"
                f"💰 Remaining: **{result['coins']:,}**")

        # Parts first, through the shared transaction. This used to be a
        # get_user -> mutate -> update_user sequence, i.e. the exact
        # read-modify-write race `database.mutate_user` was written to kill —
        # and it was guarding a coin purchase. Two `;buy` calls landing
        # together could both read the same balance and both succeed.
        part = _parts_by_name().get(item_name.lower())
        if part:
            try:
                result = await mutate_user(
                    ctx.author.id,
                    lambda prof: apply_part_purchase(prof, part["name"]))
            except PurchaseError as exc:
                return await ctx.send(f"❌ {exc}")
            return await ctx.send(
                f"✅ Bought **{part['name']}** for "
                f"**{result['spent']:,} coins**!\n"
                f"💰 Remaining: **{result['coins']:,}**"
            )

        # Check if they're trying to buy a booster pack
        # Supports: ;buy booster  |  ;buy booster pack  |  ;buy booster 3  |  ;buy pack 5
        name_lower = item_name.lower().strip()
        booster_amount = None
        for prefix in ("booster pack", "booster", "pack"):
            if name_lower == prefix:
                booster_amount = 1
                break
            if name_lower.startswith(prefix + " "):
                suffix = name_lower[len(prefix):].strip()
                if suffix.isdigit():
                    booster_amount = int(suffix)
                    break
        if booster_amount is not None:
            booster_cog = self.bot.get_cog("Booster")
            if booster_cog is None:
                await ctx.send("❌ The Booster system is currently unavailable.")
                return
            await ctx.invoke(booster_cog.booster, amount=booster_amount)
            return

        await ctx.send(
            f"❌ **{item_name}** not found. Use `;shop` to see available parts.\n"
            f"💡 To buy a Booster Pack, use `;buy booster pack`."
        )

    # ── ;beyslots ─────────────────────────────────────────────────────────────

    @commands.command(name="beyslots", aliases=["invslots", "invspace"])
    async def beyslots(self, ctx: commands.Context, action: str = None,
                    amount: int = 1) -> None:
        """🎒 Inventory space. `;beyslots` to check, `;beyslots buy [n]`."""
        from utils import inventory as INV

        profile = await get_user(ctx.author.id)

        if str(action or "").lower() not in ("buy", "purchase", "add"):
            listed = len(profile.get("marketplace_listings") or [])
            e = discord.Embed(
                title="🎒 Inventory space",
                description=(
                    f"Every player starts with **{INV.BASE_INVENTORY_SLOTS}** "
                    f"slots. Extra slots are 🪙 **{INV.EXTRA_SLOT_PRICE:,}** "
                    f"each, permanent, up to **{INV.MAX_INVENTORY_SLOTS:,}**."),
                colour=0x3498db,
            )
            e.add_field(name="Used",
                        value=f"**{INV.used(profile):,}** / "
                              f"{INV.capacity(profile):,}", inline=True)
            e.add_field(name="Free", value=f"**{INV.free(profile):,}**",
                        inline=True)
            if listed:
                # Say this out loud — a player who cannot find the missing
                # slots should not have to guess where they went.
                e.add_field(
                    name="On the marketplace",
                    value=f"**{listed}** listed bey(s) still take up a slot "
                          f"each — cancelling always fits.",
                    inline=False)
            e.set_footer(text=f"You have 🪙 {int(profile.get('coins', 0) or 0):,}"
                              f"  ·  ;beyslots buy [n]")
            return await ctx.send(embed=e)

        try:
            res = await INV.buy_slots_for(ctx.author.id, max(1, int(amount)))
        except INV.SlotError as exc:
            return await ctx.send(f"❌ {exc}")

        await ctx.send(
            f"✅ Bought **{res['bought']:,}** slot(s) for 🪙 "
            f"**{res['spent']:,}**.\n"
            f"🎒 Capacity is now **{res['capacity']:,}**  ·  "
            f"💰 Remaining: **{res['coins']:,}**")

    # ── ;surge ────────────────────────────────────────────────────────────────

    @commands.command(name="surge", aliases=["expsurge", "xpsurge"])
    async def surge(self, ctx: commands.Context, action: str = None) -> None:
        """⚡ 10x EXP for an hour. `;surge` to check, `;surge buy` to buy."""
        from utils import xp_boost as XB

        profile = await get_user(ctx.author.id)
        until   = XB.surge_until(profile)
        coins   = int(profile.get("coins", 0) or 0)

        if str(action or "").lower() not in ("buy", "purchase", "get"):
            e = discord.Embed(
                title="⚡ EXP Surge",
                description=(
                    f"**{int(XB.XP_SURGE_MULT)}x EXP** for "
                    f"**{XB.XP_SURGE_SECONDS // 60} minutes**.\n\n"
                    "Boosts **bey EXP and Trainer EXP** from battles, Story "
                    "and boss fights. Chat messages boost **bey EXP only** — "
                    "Trainer EXP from chat stays at its normal rate.\n\n"
                    "Buying while one is running **extends** it rather than "
                    "overlapping."),
                colour=0xf1c40f,
            )
            e.add_field(name="Price", value=f"🪙 {XB.XP_SURGE_PRICE:,}",
                        inline=True)
            e.add_field(name="Your coins", value=f"🪙 {coins:,}", inline=True)
            e.add_field(
                name="Status",
                value=(f"🟢 **Active** — ends <t:{until}:R>" if until
                       else "⚫ Not running"),
                inline=False)
            e.set_footer(text="`;surge buy` to start one")
            return await ctx.send(embed=e)

        try:
            res = await XB.buy_for(ctx.author.id)
        except XB.SurgeError as exc:
            return await ctx.send(f"❌ {exc}")

        await ctx.send(
            ("⚡ **EXP Surge extended!**" if res["extended"]
             else "⚡ **EXP Surge active!**")
            + f" {int(XB.XP_SURGE_MULT)}x EXP until <t:{res['until']}:T> "
              f"(<t:{res['until']}:R>).\n"
              f"💰 Remaining: **{res['coins']:,}**")

    # ── ;sell <part> ──────────────────────────────────────────────────────────

    @commands.command(
        name="sell",
        help="Sell a part from your collection for 50% of its purchase price.\n\nExample: ;sell Destroy Driver",
        brief="Sell a part 💸",
    )
    async def sell(self, ctx: commands.Context, *, part_name: str) -> None:
        profile = await get_user(ctx.author.id)
        owned_parts: list[str] = profile.get("parts", [])

        # Case-insensitive match against owned parts
        match = next((p for p in owned_parts if p.lower() == part_name.lower()), None)
        if not match:
            return await ctx.send(
                f"❌ You don't own a part called **{part_name}**.\n"
                f"Use `;shop` to see available parts, or check your inventory."
            )

        # Look up catalog price — part may have been removed from catalog
        part = _parts_by_name().get(match.lower())
        if not part:
            return await ctx.send(
                f"❌ **{match}** is no longer in the catalog and cannot be sold.\n"
                f"Contact a server admin if you think this is a mistake."
            )

        refund = int(part["price"] * SELL_RATIO)

        from utils.bey_components import equip, select_instance, EquipmentError
        def sell_owned(current):
            if match not in current.get("parts", []):
                raise EquipmentError("This part is no longer owned.")
            was_equipped = match in current.get("equipped_parts", [])
            old_selection = {key: copy.deepcopy(current.get(key)) for key in ("active_beyblade", "active_bey_instance", "active_copy", "active_custom_bey", "equipped_deck")}
            for entry in current.get("bey_instances", []):
                from utils.bey_components import definition_for
                for ident in list(entry["parts"].values()):
                    definition = definition_for(current, ident)
                    if definition and definition["name"] == match:
                        select_instance(current, entry["instance_id"])
                        equip(current, ident, remove=True)
            current.update(old_selection)
            current["parts"].remove(match)
            current["equipped_parts"] = [n for n in current.get("equipped_parts", []) if n != match]
            current["coins"] = current.get("coins", 0) + refund
            return was_equipped, current["coins"]
        try:
            was_equipped, coins = await mutate_user(ctx.author.id, sell_owned)
        except EquipmentError as exc:
            return await ctx.send(f"❌ {exc}")

        unequip_note = " *(auto-unequipped)*" if was_equipped else ""
        await ctx.send(
            f"💸 Sold **{match}**{unequip_note} for **{refund:,} coins** (50% of {part['price']:,}).\n"
            f"💰 Balance: **{coins:,} coins**"
        )

    # ── ;quicksell <bey name> ─────────────────────────────────────────────────

    @commands.command(
        name="quicksell",
        aliases=["qs", "fastsell"],
        help=(
            "Instantly sell a Beyblade from your inventory for a flat coin payout\n"
            "based on its rarity.\n\n"
            "Payout table:\n"
            "  Common    →      250 coins\n"
            "  Rare      →      600 coins\n"
            "  Epic      →    1,500 coins\n"
            "  Legendary →    4,000 coins\n"
            "  Mythic    →   10,000 coins\n"
            "  Ultimate  →   20,000 coins\n"
            "  Exclusive →   ❌ Cannot be quick-sold\n\n"
            "You'll be asked to confirm before the sale goes through.\n"
            "You cannot quick-sell your currently equipped Bey.\n\n"
            "Tip: listing on `;marketplace` usually earns more — quick-sell\n"
            "is for when you want coins immediately.\n\n"
            "Example: ;quicksell Dynamite Belial"
        ),
        brief="Instantly sell a Bey for coins 💨💸",
    )
    async def quicksell(self, ctx: commands.Context, *, bey_name: str) -> None:
        profile   = await get_user(ctx.author.id)
        # Reconciliation normalizes both legacy dictionary and string copies.
        inventory = [e["name"] for e in profile.get("bey_instances", [])]

        match = next((b for b in inventory if b.lower() == bey_name.lower()), None)
        if not match:
            return await ctx.send(
                f"❌ **{bey_name}** not found in your inventory.\n"
                f"Use `;inventory` to see your Beys."
            )

        from utils.bey_deck import is_equipped_in_deck
        copies_count = sum(1 for b in inventory if b.lower() == match.lower())
        deck_slot = is_equipped_in_deck(profile, name=match)
        if deck_slot is not None and copies_count <= 1:
            return await ctx.send(
                f"❌ **{match}** is equipped in **Deck Slot {deck_slot}**!\n"
                f"Unequip or swap it in `;deck` before quick-selling."
            )

        from utils.bey_favorites import protected_sale_ids, bump_sale_revision
        protected = protected_sale_ids(profile)
        sale_id = next((e["instance_id"] for e in profile.get("bey_instances", [])
                        if e["name"].casefold() == match.casefold() and e["instance_id"] not in protected), None)
        if sale_id is None:
            return await ctx.send("⭐ No sellable copy. Unstar or unequip the copy in `;inv` first.")

        # Look up rarity
        all_beys = load_beyblades()
        bey_data = all_beys.get(match, {})
        rarity   = bey_data.get("rarity", "Common")
        r_emoji  = RARITY_EMOJIS.get(rarity, "⚪")

        if rarity in BEY_QUICKSELL_BLOCKED:
            return await ctx.send(
                f"❌ {r_emoji} **{match}** is **{rarity}** rarity and cannot be quick-sold.\n"
                f"List it on `;marketplace` if you want to trade it."
            )

        payout = BEY_QUICKSELL_VALUE.get(rarity, BEY_QUICKSELL_VALUE["Common"])

        # Confirmation view
        class ConfirmView(ui.View):
            def __init__(self):
                super().__init__(timeout=30)
                self.confirmed = False

            @ui.button(label="✅ Confirm", style=discord.ButtonStyle.danger)
            async def confirm(self, interaction: discord.Interaction, _: ui.Button):
                if interaction.user.id != ctx.author.id:
                    await interaction.response.send_message("Not your sale!", ephemeral=True)
                    return
                await interaction.response.defer()
                self.confirmed = True
                self.stop()

            @ui.button(label="❌ Cancel", style=discord.ButtonStyle.secondary)
            async def cancel(self, interaction: discord.Interaction, _: ui.Button):
                if interaction.user.id != ctx.author.id:
                    await interaction.response.send_message("Not your sale!", ephemeral=True)
                    return
                await interaction.response.defer()
                self.stop()

        view = ConfirmView()
        confirm_msg = await ctx.send(
            f"⚠️ Quick-sell **{r_emoji} {match}** ({rarity}) for **{payout:,} coins**?\n"
            f"*Listing on `;marketplace` may earn more. This cannot be undone.*",
            view=view,
        )
        await view.wait()
        await confirm_msg.edit(view=None)

        if not view.confirmed:
            return await ctx.send(f"↩️ Quick-sell cancelled. **{match}** stays in your inventory.")

        # Re-fetch in case of concurrent updates; use detach_bey so unequipped copies detach cleanly
        from utils.bey_components import detach_bey, EquipmentError
        def do_quicksell(current):
            if not any(e["instance_id"] == sale_id for e in current.get("bey_instances", [])):
                raise EquipmentError("The selected copy is no longer owned.")
            if sale_id in protected_sale_ids(current):
                raise EquipmentError("That copy is now favorited or otherwise protected.")
            detach_bey(current, sale_id, prefer_unequipped=True)
            current["coins"] = current.get("coins", 0) + payout
            bump_sale_revision(current)
            return current["coins"]
        try:
            new_coins = await mutate_user(ctx.author.id, do_quicksell)
        except EquipmentError as exc:
            return await ctx.send(f"❌ {exc}")

        embed = discord.Embed(
            title="💨💸 Quick Sell!",
            description=(
                f"{r_emoji} **{match}** sold for **{payout:,} coins**!\n"
                f"Rarity: {rarity}\n"
                f"💰 New balance: **{new_coins:,} coins**"
            ),
            color=discord.Color.gold(),
        )
        await ctx.send(embed=embed)

    # ── ;myparts ──────────────────────────────────────────────────────────────

    @commands.command(
        name="myparts", aliases=["partsinv"],
        help="Show all your owned parts and your current equipped loadout.",
        brief="Show your parts inventory ⚙️",
    )
    async def myparts(self, ctx: commands.Context) -> None:
        profile  = await get_user(ctx.author.id)
        from utils.bey_components import owned_parts
        items = owned_parts(profile)
        holders = {e['instance_id']: e['name'] for e in profile.get('bey_instances', [])}

        stacked: dict[str, dict] = {}
        for p in items:
            key = p["name"].casefold()
            if key not in stacked:
                stacked[key] = {
                    "name": p["name"],
                    "stats": p.get("stats") or {},
                    "count": 0,
                    "equipped": 0,
                    "holders": []
                }
            stacked[key]["count"] += 1
            if p.get("equipped_on"):
                stacked[key]["equipped"] += 1
                holder_name = holders.get(p["equipped_on"])
                if holder_name and holder_name not in stacked[key]["holders"]:
                    stacked[key]["holders"].append(holder_name)

        rows = []
        for p in stacked.values():
            st = p["stats"]
            avail = p["count"] - p["equipped"]
            cnt_str = f" `{p['count']}x`" if p["count"] > 1 else ""
            stat_str = f"HP {st.get('hp', 0)} / ATK {st.get('attack', 0)} / DEF {st.get('defense', 0)} / STM {st.get('stamina', 0)}"
            if p["count"] > 1:
                eq_str = f" · {p['equipped']} equipped, {avail} available"
            elif p["equipped"]:
                eq_str = f" · equipped on **{p['holders'][0] if p['holders'] else 'Bey'}**"
            else:
                eq_str = " · available"
            rows.append(f"**{p['name']}**{cnt_str}\n{stat_str}{eq_str}")

        from collections import Counter
        legacy_rings = [n for n in profile.get("parts", []) if not REGISTRY.part(n)]
        ring_counts = Counter(legacy_rings)
        for r_name, r_cnt in ring_counts.items():
            r_str = f" `{r_cnt}x`" if r_cnt > 1 else ""
            rows.append(f"**{r_name}** (Ring){r_str}")
        if not rows:
            return await ctx.send("You do not own any parts yet.")
        pages = []
        for start in range(0, len(rows), 8):
            embed = discord.Embed(title=f"⚙️ {ctx.author.display_name}'s Parts",
                description="`;equippart <name or physical ID>` to replace a slot or swap with another Bey.\n\n" + "\n".join(rows[start:start+8]),
                color=discord.Color.teal())
            embed.set_footer(text=f"Owned: {len(rows)} · Page {start // 8 + 1}/{(len(rows)+7)//8}")
            pages.append(embed)
        await ctx.send(embed=pages[0], view=ShopView(pages, ctx.author.id))

    # ── ;equippart <name> ─────────────────────────────────────────────────────

    @commands.command(
        name="equippart", aliases=["ep", "equip_part"],
        help=(
            "Equip a part onto your active Beyblade.\n"
            "One part per slot (Ring / Disk / Driver).\n"
            "Equipping a spare returns the old part to inventory.\n"
            "A part equipped on another Bey swaps their parts if both are compatible.\n"
            "Use a physical part ID from ;myparts to choose an exact copy.\n\n"
            "Example: ;equippart Destroy Driver"
        ),
        brief="Equip a part ✅",
    )
    async def equippart(self, ctx: commands.Context, *, part_name: str) -> None:
        profile = await get_user(ctx.author.id)
        from utils.character_registry import REGISTRY
        from utils.bey_components import equip, EquipmentError, definition_for
        modular_part = definition_for(profile, part_name) or REGISTRY.part(part_name)
        if modular_part and REGISTRY.find_bey(profile.get("active_beyblade", "")):
            try:
                result = await mutate_user(ctx.author.id, lambda p: equip(p, part_name))
            except EquipmentError as exc:
                return await ctx.send(f"❌ {exc}")
            if result['unchanged']:
                return await ctx.send(f"✅ **{result['part']}** is already equipped on your active Bey copy.")
            if result['swapped_with']:
                return await ctx.send(
                    f"🔄 **{result['part']}** equipped on your active Bey copy. "
                    f"**{result['previous_part']}** moved to **{result['swapped_with']}** "
                    f"(`{result['swapped_instance_id']}`).")
            return await ctx.send(
                f"✅ **{result['part']}** equipped on your active Bey copy. "
                f"**{result['previous_part']}** returned to your parts inventory.")
        owned   = profile.get("parts", [])
        catalog = _parts_by_name()

        match = next((p for p in owned if p.lower() == part_name.lower()), None)
        if not match:
            return await ctx.send(
                f"❌ You don't own **{part_name}**.\n"
                f"Check `;myparts` or `;shop` to browse available parts."
            )

        part  = catalog.get(match.lower())
        if not part:
            return await ctx.send(
                f"❌ **{match}** is no longer in the parts catalog.\n"
                f"Contact an admin if you think this is a mistake."
            )
        ptype = part["type"]
        emoji = PART_TYPE_EMOJI[ptype]
        label = PART_TYPE_LABEL[ptype]

        equipped: list[str] = profile.get("equipped_parts", [])

        if match in equipped:
            return await ctx.send(f"✅ **{match}** is already equipped in your {label} slot!")

        # Remove any existing part of the same type from the slot
        replaced = None
        for existing in list(equipped):
            ep = catalog.get(existing.lower())
            if ep and ep["type"] == ptype:
                equipped.remove(existing)
                replaced = existing
                break

        equipped.append(match)
        profile["equipped_parts"] = equipped
        await update_user(ctx.author.id, profile)

        # Through `part_penalties`, not the legacy pair. Reading
        # `penalty_stat`/`penalty` directly missed every part that uses the
        # newer `penalties` dict — Ragnarok Core printed "+120 Attack" and no
        # downside at all, while the Loadout total two lines below (which does
        # use this helper) disagreed with it in the same message.
        pen_line = ""
        penalties = part_penalties(part)
        if penalties:
            pen_line = "\n" + "\n".join(
                f"⬇️ −{amount} {stat.capitalize()} (tradeoff)"
                for stat, amount in sorted(penalties.items()))
        msg = f"{emoji} **{match}** equipped in {label} slot!\n⬆️ +{part['bonus']} {part['stat'].capitalize()} now active in battles.{pen_line}"
        if replaced:
            msg += f"\n↩️ **{replaced}** moved back to inventory."

        # The NET of the whole loadout, not just this part. Two thirds of the
        # catalogue carries a penalty, so a matched pair can cancel out
        # exactly — equip a +30 defence disk over a −30 defence driver and the
        # stat does not move. Without this line that reads as "the part did
        # nothing"; with it, the player can see what their loadout is worth and
        # which slot is fighting which.
        net = get_part_stat_deltas(equipped)
        if net:
            shown = "  ".join(
                f"{'+' if v > 0 else ''}{v} {s.capitalize()}"
                for s, v in sorted(net.items()) if v)
            msg += (f"\n\n📊 **Loadout total:** {shown or 'no net change'}"
                    if shown else
                    "\n\n📊 **Loadout total:** no net change — your parts "
                    "are cancelling each other out.")
        await ctx.send(msg)

    # ── ;unequippart <name> ───────────────────────────────────────────────────

    @commands.command(
        name="unequippart", aliases=["uep", "unequip_part"],
        help=(
            "Remove a part from your equipped loadout.\n"
            "The part stays in your inventory and can be re-equipped anytime.\n\n"
            "Example: ;unequippart Destroy Driver"
        ),
        brief="Unequip a part ❌",
    )
    async def unequippart(self, ctx: commands.Context, *, part_name: str) -> None:
        profile  = await get_user(ctx.author.id)
        from utils.character_registry import REGISTRY
        from utils.bey_components import equip, EquipmentError, definition_for
        if (definition_for(profile, part_name) or REGISTRY.part(part_name)) and REGISTRY.find_bey(profile.get("active_beyblade", "")):
            try:
                result = await mutate_user(ctx.author.id, lambda p: equip(p, part_name, remove=True))
            except EquipmentError as exc:
                return await ctx.send(f"❌ {exc}")
            return await ctx.send(f"✅ Returned the previous part to inventory and equipped **{result['part']}**.")
        equipped: list[str] = profile.get("equipped_parts", [])

        match = next((p for p in equipped if p.lower() == part_name.lower()), None)
        if not match:
            return await ctx.send(
                f"❌ **{part_name}** is not currently equipped.\n"
                f"Use `;myparts` to see your loadout."
            )

        equipped.remove(match)
        profile["equipped_parts"] = equipped
        await update_user(ctx.author.id, profile)

        catalog = _parts_by_name()
        part    = catalog.get(match.lower())
        label   = PART_TYPE_LABEL.get(part["type"], "Part") if part else "Part"

        await ctx.send(
            f"✅ **{match}** unequipped from {label} slot.\n"
            f"Still in your inventory — `;equippart {match}` to re-equip."
        )
# ══════════════════════════════════════════════════════════════════════════════
#  Booster Pack System  (added by Friend 3)
# ══════════════════════════════════════════════════════════════════════════════

BOOSTER_PACK_PRICE = 5000   # coins per pack
BOOSTER_PACK_ROLLS = 7      # beys revealed per pack

# A blade carrying this key is NOT part of the weighted pool. It is rolled
# separately, once per pack, at an independent 1-in-N chance.
#
# Why it cannot just be a rarity weight: the weights below are relative shares
# of a ~12-blade pool, so even a weight of 1 lands roughly one pack in thirty.
# There is no weight small enough to express "one in five million" without
# distorting every other blade's odds by the same denominator.
#
# The odds are deliberately never rendered. Nothing reads this key except
# _roll_hidden below — not `;info`, not the pack embed, not the help text —
# and a player who pulls one sees an ordinary pack result. Keep it that way.
HIDDEN_DROP_KEY = "hidden_drop_one_in"


def _load_booster_pool() -> list[dict]:
    """Return the Beys the weighted roll may produce.

    Booster-exclusive, minus anything with a hidden drop chance — those are
    not in the pool at all, so they can never come out of `_weighted_roll`.
    """
    try:
        all_beys: dict = load_beyblades()
    except Exception as e:
        logger.warning("Failed to load beyblades for booster pool: %s", e)
        return []
    # `obtainable` drops anything past its limited-time window and anything
    # bound to named owners — a shared pool has no player in hand, so
    # owner-bound content must never be in it.
    return [bey for bey in all_beys.values()
            if bey.get("booster_exclusive") is True
            and not bey.get(HIDDEN_DROP_KEY)
            and obtainable(bey)]


def _hidden_drop_pool() -> list[dict]:
    """Booster Beys that roll on their own independent chance."""
    try:
        all_beys: dict = load_beyblades()
    except Exception as e:                               # noqa: BLE001
        logger.warning("Failed to load beyblades for hidden pool: %s", e)
        return []
    out = []
    for bey in all_beys.values():
        try:
            n = int(bey.get(HIDDEN_DROP_KEY) or 0)
        except (TypeError, ValueError):
            continue
        if n > 0 and bey.get("booster_exclusive") is True and obtainable(bey):
            out.append(bey)
    return out


def _roll_hidden(hidden: list[dict]) -> dict | None:
    """One pack's worth of hidden rolls. Returns the winner, or None.

    Each candidate gets its own independent 1-in-N test; the first to hit
    wins the pack. With one candidate at 1-in-5,000,000 this returns None
    essentially always, which is the intent.
    """
    for bey in hidden:
        try:
            n = int(bey.get(HIDDEN_DROP_KEY) or 0)
        except (TypeError, ValueError):
            continue
        if n > 0 and random.randrange(n) == 0:
            return bey
    return None


# Rarity → weight mapping (higher = more likely within the exclusive pool)
_RARITY_WEIGHTS = {
    "Common":    100,
    "Rare":       60,
    "Epic":       30,
    "Legendary":  10,
    "Mythic":      4,
    "Exclusive":   2,
    "Ultimate":    1,
}


def _weighted_roll(pool: list[dict], k: int = 1) -> list[dict]:
    """Roll k beys from the pool using rarity-based weights (with replacement)."""
    if not pool:
        return []
    weights = [_RARITY_WEIGHTS.get(b.get("rarity", "Common"), 10) for b in pool]
    return random.choices(pool, weights=weights, k=k)


class BoosterCog(commands.Cog, name="Booster"):
    """Buy booster packs to obtain exclusive Beys."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    # ── ;booster ──────────────────────────────────────────────────────────────

    @commands.command(
        name="booster",
        aliases=["boosterpack", "pack"],
        help=(
            f"Purchase Booster Pack(s) for {BOOSTER_PACK_PRICE:,} coins each.\n\n"
            f"Each pack reveals {BOOSTER_PACK_ROLLS} Beys drawn exclusively from the\n"
            "booster-only pool — Beys that CANNOT appear in normal wild spawns\n"
            "or battle rewards.\n\n"
            f"You receive ONE random Bey per pack from your {BOOSTER_PACK_ROLLS}-Bey reveal.\n\n"
            "Buy multiple packs at once:\n"
            "  ;booster       — buy 1 pack\n"
            "  ;booster 5     — buy 5 packs\n"
            "  ;booster 50    — buy max (50 packs)\n\n"
            "Note: rarity still applies within the pack — Legendary pulls are\n"
            "rarer than Rare pulls.\n\n"
            "If you get duplicate Beys, you'll be asked if you want to auto-sell\n"
            "duplicates for instant coins at quicksell value!\n"
        ),
    )
    async def booster(self, ctx: commands.Context, amount: int = 1) -> None:
        """Buy one or more booster packs to obtain exclusive Beyblades."""
        MAX_PACKS = 50
        amount = max(1, min(amount, MAX_PACKS))

        requested = amount
        pool = _load_booster_pool()
        if not pool:
            await ctx.send("❌ No booster-exclusive Beys are available right now.")
            return
        hidden = _hidden_drop_pool()

        # Recheck the real balance and storage room in the same transaction
        # that grants every pack. Concurrent commands may never overwrite a
        # purchase, spend an already-used slot, or show an uncommitted reward.
        from utils.inventory import free as _inv_free, full_message
        from utils.bey_components import reconcile

        def purchase(user):
            coins = user.get("coins", 0)
            room = _inv_free(user)
            if room <= 0:
                raise PurchaseError(full_message(user, "a booster pack's bey"))
            amount = requested
            if room < amount:
                amount = room
            total_cost = BOOSTER_PACK_PRICE * amount
            if coins < total_cost:
                shortage = total_cost - coins
                affordable = coins // BOOSTER_PACK_PRICE
                hint = (
                    f" You can afford **{affordable}** pack(s) — try `;booster {affordable}`."
                    if affordable > 0 else ""
                )
                raise PurchaseError(
                    f"❌ You need **{total_cost:,} coins** for {amount} pack(s) "
                    f"({BOOSTER_PACK_PRICE:,} × {amount}). "
                    f"You only have **{coins:,} coins** — short by **{shortage:,}**.{hint}"
                )

            user["coins"] = coins - total_cost
            user.setdefault("inventory", [])
            pack_results = []
            for _ in range(amount):
                revealed = _weighted_roll(pool, BOOSTER_PACK_ROLLS)
                # Replace the winning slot, retaining the same hidden odds.
                rare = _roll_hidden(hidden)
                if rare is not None:
                    revealed[0] = rare
                    logger.info("Hidden booster drop: %s -> user %s",
                                rare.get("name"), ctx.author.id)
                won = revealed[0]
                user["inventory"].append(won["name"])
                pack_results.append((revealed, won))

            # Capture the actual physical copies created by this purchase
            # under the lock; sale confirmation must not select a later pull.
            reconcile(user)
            new_entries = [(e["instance_id"], e["name"])
                           for e in user["bey_instances"][-len(pack_results):]]
            bump_shop_rewards_revision(user)
            return amount, total_cost, user["coins"], pack_results, new_entries

        try:
            amount, total_cost, remaining_coins, pack_results, new_entries = await mutate_user(
                ctx.author.id, purchase)
        except PurchaseError as exc:
            return await ctx.send(str(exc))

        if amount < requested:
            await ctx.send(
                f"🎒 Room for **{amount}** more bey(s), not {requested} — buying "
                f"**{amount}** pack(s). `;beyslots` for more space.")

        # ── Detect duplicates among pack winnings ──
        won_names = [won["name"] for _, won in pack_results]
        seen: dict[str, int] = {}
        for name in won_names:
            seen[name] = seen.get(name, 0) + 1
        # duplicates = beys won MORE than once in this purchase (extras beyond the first)
        duplicates: dict[str, dict] = {
            name: next(won for _, won in pack_results if won["name"] == name)
            for name, count in seen.items()
            if count > 1
        }
        # extra_counts tracks how many extras (copies beyond 1) to remove if sold
        extra_counts: dict[str, int] = {name: count - 1 for name, count in seen.items() if count > 1}
        pack_seen = set()
        extra_ids = {}
        for instance_id, name in new_entries:
            if name in pack_seen and name in extra_counts:
                extra_ids[instance_id] = name
            pack_seen.add(name)

        # Show initial results and ask about duplicates
        if amount == 1:
            # Single pack — no duplicates possible
            revealed, won = pack_results[0]
            rarity_emoji  = RARITY_EMOJIS.get(won.get("rarity", "Common"), "⚪")
            reveal_list   = "\n".join(
                f"{RARITY_EMOJIS.get(b.get('rarity', 'Common'), '⚪')} {b['name']}"
                for b in revealed
            )
            embed = discord.Embed(
                title="🎁 Booster Pack Opened!",
                description=(
                    f"**{BOOSTER_PACK_ROLLS} Beys revealed:**\n{reveal_list}\n\n"
                    f"✅ You received: {rarity_emoji} **{won['name']}**!"
                ),
                colour=0xFFD700,
            )
            embed.set_footer(text=f"Remaining coins: {remaining_coins:,}")
            await ctx.send(embed=embed)
        else:
            # Multi-pack case — may have duplicates
            winnings_lines = "\n".join(
                f"{i+1}. {RARITY_EMOJIS.get(won.get('rarity', 'Common'), '⚪')} **{won['name']}**"
                for i, (_, won) in enumerate(pack_results)
            )
            embed = discord.Embed(
                title=f"🎁 {amount} Booster Packs Opened!",
                description=(
                    f"**Spent:** {total_cost:,} coins ({BOOSTER_PACK_PRICE:,} × {amount})\n\n"
                    f"**Beys received:**\n{winnings_lines}"
                ),
                colour=0xFFD700,
            )
            embed.set_footer(text=f"Remaining coins: {remaining_coins:,} | All Beys added to inventory")
            await ctx.send(embed=embed)

            # ── Handle duplicates ──
            if duplicates:
                await self._handle_duplicate_sale_prompt(ctx, duplicates, extra_counts, extra_ids)
        

    async def _handle_duplicate_sale_prompt(
        self,
        ctx: commands.Context,
        duplicates: dict[str, dict],
        extra_counts: dict[str, int],
        extra_ids: dict[str, str],
    ) -> None:
        """
        Prompt user to auto-sell duplicate Beys from booster packs.
        Re-fetches the profile to avoid stomping the pack-open save.
        Offers only still-eligible physical copies from the pack extras.
        """
        from utils.bey_bulk_sale import duplicate_sale_prices, settle_duplicate_sale
        from utils.character_registry import REGISTRY
        prices_by_id = duplicate_sale_prices(await get_user(ctx.author.id), ctx.author.id, extra_ids)
        total_refund = 0
        dup_list = []

        for bey_name in duplicates:
            eligible = [iid for iid, name in extra_ids.items()
                        if name == bey_name and iid in prices_by_id]
            if not eligible:
                continue
            rarity = REGISTRY.find_bey(bey_name)["rarity"]
            extras = len(eligible)
            refund = sum(prices_by_id[iid] for iid in eligible)
            total_refund += refund
            r_emoji = RARITY_EMOJIS.get(rarity, "⚪")
            dup_list.append(f"{r_emoji} **{bey_name}** ×{extras} ({rarity}) → {refund:,} coins")

        if not prices_by_id:
            return

        dup_text = "\n".join(dup_list)

        # Confirmation view for auto-sale
        class DuplicateSaleView(ui.View):
            def __init__(self):
                super().__init__(timeout=30)
                self.sell_duplicates = False

            @ui.button(label="✅ Auto-Sell Duplicates", style=discord.ButtonStyle.success)
            async def sell_btn(self, interaction: discord.Interaction, _: ui.Button):
                if interaction.user.id != ctx.author.id:
                    await interaction.response.send_message("Not your sale!", ephemeral=True)
                    return
                await interaction.response.defer()
                self.sell_duplicates = True
                self.stop()

            @ui.button(label="❌ Keep Them", style=discord.ButtonStyle.secondary)
            async def keep_btn(self, interaction: discord.Interaction, _: ui.Button):
                if interaction.user.id != ctx.author.id:
                    await interaction.response.send_message("Not your decision!", ephemeral=True)
                    return
                await interaction.response.defer()
                self.stop()

        view = DuplicateSaleView()
        prompt_msg = await ctx.send(
            f"⚠️ **Duplicate Beys Detected!**\n\n"
            f"You received the same Beyblade(s) in multiple packs:\n{dup_text}\n\n"
            f"**Total refund if sold: {total_refund:,} coins**\n\n"
            f"Would you like to auto-sell these duplicates for instant coins?",
            view=view,
        )

        await view.wait()
        await prompt_msg.edit(view=None)

        if view.sell_duplicates:
            sold, earned, balance = await mutate_user(
                ctx.author.id, lambda p: settle_duplicate_sale(p, ctx.author.id, prices_by_id))
            if not sold:
                return await ctx.send("⭐ All previewed copies are protected or unavailable. Nothing was sold.")
            from collections import Counter
            sold_counts = Counter(e["name"] for e in sold)
            sold_text = "\n".join(f"**{name}** ×{count}" for name, count in sold_counts.items())
            embed = discord.Embed(
                title="💸 Duplicates Auto-Sold!",
                description=(
                    f"**Sold:**\n{sold_text}\n\n"
                    f"💰 Refunded: **{earned:,} coins**\n"
                    f"New balance: **{balance:,} coins**"
                ),
                color=discord.Color.gold(),
            )
            await ctx.send(embed=embed)
        else:
            await ctx.send(
                f"👍 Kept your duplicates! You now have all these Beys in your inventory.\n"
                f"You can always `;quicksell` or `;sellbey` them later."
            )


# ══════════════════════════════════════════════════════════════════════════════
#  Player Marketplace  — sell Beys to other players
#
#  Listings are stored in the seller's profile under:
#    profile["marketplace_listings"] = [
#        {"bey_name": str, "price": int, "listed_at": ISO str}, ...
#    ]
#
#  Commands
#  --------
#    ;sellbey <bey name> <price>   — list a Bey for sale
#    ;cancellisting <bey name>     — pull your listing
#    ;marketplace                  — browse all active listings
#    ;buybey <seller @> <bey name> — purchase a listed Bey
# ══════════════════════════════════════════════════════════════════════════════

MARKETPLACE_MIN = MG.MIN_PRICE


# Guild member lookups are not global users: keep marketplace visibility
# guild-scoped without one REST request for every seller on every refresh.
MARKET_MEMBER_BATCH = 100
MARKET_MEMBER_TTL = 60.0
MARKET_NEGATIVE_LIMIT = 10_000
MARKET_QUERY_BUDGET = 6.0


class MarketplacePages:
    """Render only the page a player opens, not every page in a large market."""
    PAGE_SIZE = 8

    def __init__(self, listings, incomplete=False):
        self.listings = listings
        self.incomplete = incomplete

    def __len__(self):
        return (len(self.listings) + self.PAGE_SIZE - 1) // self.PAGE_SIZE

    def __getitem__(self, index):
        if not 0 <= index < len(self):
            raise IndexError(index)
        description = ("Beys listed for sale by other players.\n"
                       "`;buybey @seller <bey name>` to purchase.\n"
                       + MG.PRICE_RULES + "\n──────────────────────────────────────")
        if self.incomplete:
            description += "\n⚠️ Some sellers could not be checked; reopen the market to retry."
        embed = discord.Embed(title="🏪 Player Marketplace", description=description,
                              color=discord.Color.purple())
        start = index * self.PAGE_SIZE
        for seller, listing in self.listings[start:start + self.PAGE_SIZE]:
            bey_data = MG.REGISTRY.find_bey(listing["bey_name"]) or {}
            rarity = bey_data.get("rarity", "Common")
            emoji = RARITY_EMOJIS.get(rarity, "⚪")
            embed.add_field(
                name=f"{emoji} {listing['bey_name']} — **{MG.format_price(listing['price'])} coins**",
                value=f"Seller: {seller.display_name} | Rarity: {rarity}", inline=False,
            )
        embed.set_footer(text=f"Page {index+1}/{len(self)} | {len(self.listings)} listing(s) total")
        return embed


class MarketplaceCog(commands.Cog, name="Marketplace"):
    """Player-to-player Beyblade marketplace."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._market_snapshot = []
        self._market_snapshot_at = 0.0
        self._market_generation = 0
        self._market_lock = asyncio.Lock()
        self._guild_locks = WeakValueDictionary()
        self._absent_members = OrderedDict()

    def _invalidate_market(self):
        self._market_generation += 1
        self._market_snapshot_at = 0.0

    async def cog_load(self):
        # One launch sweep of registered profiles, never Discord's full member list.
        try:
            users = await asyncio.to_thread(load_projected_profiles, "marketplace_listings")
            for uid, profile in users.items():
                if not MG.needs_cleanup(profile):
                    continue
                try:
                    restored, pending = await mutate_user(int(uid), MG.cleanup, touch=False)
                    if pending:
                        logger.warning("Marketplace cleanup: %s escrow recovery pending for %s", pending, uid)
                    if restored:
                        logger.info("Marketplace cleanup: returned %s listing(s) for %s", restored, uid)
                except Exception:
                    logger.exception("Marketplace cleanup failed for %s; invalid prices remain blocked", uid)
        except Exception:
            logger.exception("Marketplace startup scan failed; invalid prices remain blocked")

    @staticmethod
    def _load_listing_snapshot():
        users = load_projected_profiles("marketplace_listings", MG.TIMEOUT_FIELD,
                                        required_fields=("marketplace_listings",))
        result = []
        for uid, profile in users.items():
            try:
                uid = int(uid)
            except (ValueError, TypeError):
                continue
            if MG.restricted(profile):
                continue
            for listing in profile.get("marketplace_listings") or []:
                if MG.valid_price(listing):
                    result.append((uid, {"bey_name": listing["bey_name"],
                                         "price": MG.parse_price(listing["price"])}))
        result.sort(key=lambda row: row[1]["price"])
        return result

    async def _listings(self):
        # One shared, sorted, short-lived snapshot across guilds. No unrelated
        # inventory/component/skill data is transferred or decoded.
        async with self._market_lock:
            if self._market_snapshot_at and time.monotonic() - self._market_snapshot_at < 30:
                return self._market_snapshot
            generation = self._market_generation
            result = await asyncio.to_thread(self._load_listing_snapshot)
            if generation == self._market_generation:
                self._market_snapshot = result
                self._market_snapshot_at = time.monotonic()
            return result

    def _remember_absent(self, guild_id, uid):
        key = (guild_id, uid)
        self._absent_members[key] = time.monotonic() + MARKET_MEMBER_TTL
        self._absent_members.move_to_end(key)
        while len(self._absent_members) > MARKET_NEGATIVE_LIMIT:
            self._absent_members.popitem(last=False)

    async def _guild_members(self, guild, seller_ids):
        """Resolve only sellers, in gateway batches, with bounded fallback.

        A successful query's omissions are known non-members. Errors/timeouts
        are never cached as absences and never represented as an empty market.
        """
        gid = getattr(guild, "id", id(guild))
        lock = self._guild_locks.get(gid)
        if lock is None:
            lock = asyncio.Lock()
            self._guild_locks[gid] = lock
        async with lock:
            members = {}
            unresolved = []
            now = time.monotonic()
            for uid in dict.fromkeys(seller_ids):
                member = guild.get_member(uid)
                if member is not None:
                    members[uid] = member
                    self._absent_members.pop((gid, uid), None)
                elif not guild.chunked:
                    until = self._absent_members.get((gid, uid), 0)
                    if until <= now:
                        self._absent_members.pop((gid, uid), None)
                        unresolved.append(uid)
            if not unresolved:
                return members, False

            query = getattr(guild, "query_members", None)
            deadline = time.monotonic() + MARKET_QUERY_BUDGET
            while query and unresolved:
                batch = unresolved[:MARKET_MEMBER_BATCH]
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                try:
                    found = await asyncio.wait_for(
                        query(user_ids=batch, limit=max(5, len(batch)), cache=True), timeout=left)
                except (asyncio.TimeoutError, discord.HTTPException, discord.ClientException, ValueError):
                    break
                batch_ids = set(batch)
                matched = {member.id: member for member in found if member.id in batch_ids}
                members.update(matched)
                for uid in batch_ids - matched.keys():
                    self._remember_absent(gid, uid)
                unresolved = unresolved[len(batch):]

            # A gateway outage must not turn into hundreds of serial REST
            # requests. Small fallback batches are bounded and concurrent.
            if unresolved and len(unresolved) <= 10:
                async def fetch(uid):
                    try:
                        member = await asyncio.wait_for(guild.fetch_member(uid), timeout=3)
                    except discord.NotFound:
                        self._remember_absent(gid, uid)
                        return True
                    except (asyncio.TimeoutError, discord.HTTPException):
                        return False
                    if member is not None:
                        members[uid] = member
                        return True
                    return False
                good = await asyncio.gather(*(fetch(uid) for uid in unresolved))
                return members, not all(good)
            return members, bool(unresolved)

    # ── ;sellbey <bey name> <price> ───────────────────────────────────────────

    @commands.command(
        name="sellbey",
        help=(
            "List one of your Beyblades for sale on the player marketplace.\n\n"
            "Example:\n"
            "  ;sellbey Dynamite Belial 8000\n\n"
            "A 5% marketplace fee is taken from the sale price when it sells.\n"
            "Maximum 10 active listings. " + MG.PRICE_RULES + "\n"
            "You cannot list your currently equipped Bey.\n"
            "Use `;cancellisting <bey name>` to pull the listing."
        ),
        brief="List a Bey for sale 🏷️",
    )
    @commands.cooldown(1, 5, commands.BucketType.user)
    @commands.max_concurrency(1, per=commands.BucketType.user, wait=False)
    async def sellbey(self, ctx: commands.Context, *, args: str) -> None:
        # Parse last token as price, rest as bey name
        parts = args.rsplit(" ", 1)
        if len(parts) != 2 or MG.parse_price(parts[1]) is None:
            return await ctx.send(
                "❌ Usage: `;sellbey <bey name> <price>`\n"
                "Example: `;sellbey Dynamite Belial 8000`"
            )
        bey_name_input = parts[0].strip()
        price = MG.parse_price(parts[1])
        cap = MG.price_cap(bey_name_input)

        if price > cap:
            def penalize(current):
                MG.restrict(current)
                return MG.timeout_message(current)
            message = await mutate_user(ctx.author.id, penalize)
            self._invalidate_market()
            return await ctx.send(f"❌ Maximum listing price for this Bey is **{MG.format_price(cap)} coins**.\n" + message)

        if price < MARKETPLACE_MIN:
            return await ctx.send(
                f"❌ Minimum listing price is **{MG.format_price(MARKETPLACE_MIN)} coins**."
            )

        from utils.bey_deck import is_equipped_in_deck
        from utils.bey_components import detach_bey
        def create_listing(current):
            if MG.restricted(current):
                raise ValueError(MG.timeout_message(current))
            inventory = [e["name"] for e in current.get("bey_instances", [])]
            match = next((b for b in inventory if b.casefold() == bey_name_input.casefold()), None)
            if not match:
                raise ValueError(f"**{bey_name_input}** not found in your inventory.\nUse `;inventory` to see your Beys.")
            cur_count = sum(1 for name in inventory if name.casefold() == match.casefold())
            slot_num = is_equipped_in_deck(current, name=match)
            if slot_num is not None and cur_count <= 1:
                raise ValueError(f"**{match}** is equipped in **Deck Slot {slot_num}**!\n"
                                 "Swap or clear it in `;deck` first before listing.")
            listings = current.setdefault("marketplace_listings", [])
            if any(isinstance(l, dict) and str(l.get("bey_name", "")).casefold() == match.casefold()
                   for l in listings):
                raise ValueError(f"**{match}** is already listed on the marketplace.\n"
                                 f"Use `;cancellisting {match}` to update the price.")
            if len(listings) >= MG.MAX_LISTINGS:
                raise ValueError(f"Maximum {MG.MAX_LISTINGS} active listings. Cancel one before listing another.")
            bundle = detach_bey(current, match, prefer_unequipped=True)
            listings.append({"bey_name": match, "price": price,
                             "listed_at": datetime.now(timezone.utc).isoformat(),
                             "component_bundle": bundle})
            bump_shop_rewards_revision(current)
            return match
        try:
            match = await mutate_user(ctx.author.id, create_listing)
        except ValueError as exc:
            return await ctx.send(f"❌ {exc}")

        self._invalidate_market()
        fee = price // 20
        await ctx.send(
            f"🏷️ **{match}** listed for **{MG.format_price(price)} coins**!\n"
            f"You'll receive **{MG.format_price(price - fee)} coins** after the 5% fee when it sells.\n"
            f"Use `;cancellisting {match}` to remove the listing."
        )

    # ── ;cancellisting <bey name> ─────────────────────────────────────────────

    @commands.command(
        name="cancellisting",
        aliases=["delistbey", "removelisting"],
        help="Cancel your marketplace listing for a Bey and return it to your inventory.\n\nExample: ;cancellisting Dynamite Belial",
        brief="Cancel a Bey listing ❌",
    )
    @commands.cooldown(1, 3, commands.BucketType.user)
    async def cancellisting(self, ctx: commands.Context, *, bey_name: str) -> None:
        def cancel(current):
            listing = next((l for l in current.get("marketplace_listings", [])
                            if isinstance(l, dict) and str(l.get("bey_name", "")).casefold() == bey_name.casefold()), None)
            if not listing:
                raise ValueError(f"No active listing found for **{bey_name}**.")
            MG.restore_listing(current, listing)
            bump_shop_rewards_revision(current)
            return listing["bey_name"]
        try:
            cancelled_name = await mutate_user(ctx.author.id, cancel)
        except ValueError as exc:
            return await ctx.send(f"❌ {exc}")

        self._invalidate_market()
        await ctx.send(
            f"↩️ Listing for **{cancelled_name}** cancelled.\n"
            f"It's been returned to your inventory."
        )

    # ── ;marketplace ──────────────────────────────────────────────────────────

    @commands.command(
        name="marketplace",
        aliases=["market", "bmarket"],
        help=(
            "Browse all Beyblades currently listed for sale by other players.\n\n"
            "Purchase with: `;buybey @seller <bey name>`"
        ),
        brief="Browse the player marketplace 🏪",
    )
    @commands.guild_only()
    @commands.cooldown(1, 10, commands.BucketType.user)
    @commands.max_concurrency(1, per=commands.BucketType.user, wait=False)
    async def marketplace(self, ctx: commands.Context) -> None:
        profile = await get_user(ctx.author.id)
        if MG.restricted(profile):
            return await ctx.send(MG.timeout_message(profile))
        listings = await self._listings()
        members, incomplete = await self._guild_members(ctx.guild, [uid for uid, _ in listings])
        all_listings = [(members[uid], listing) for uid, listing in listings
                        if uid in members and not members[uid].bot]
        if not all_listings:
            if incomplete:
                return await ctx.send("⚠️ Couldn't verify all marketplace sellers. Please try again shortly.")
            return await ctx.send(
                "🏪 The marketplace is empty right now.\n"
                "List your own Beys with `;sellbey <bey name> <price>`!\n" + MG.PRICE_RULES
            )
        pages = MarketplacePages(all_listings, incomplete)
        await ctx.send(embed=pages[0], view=ShopView(pages, ctx.author.id))

    # ── ;buybey @seller <bey name> ────────────────────────────────────────────

    @commands.command(
        name="buybey",
        help=(
            "Purchase a Bey listed on the marketplace.\n\n"
            "Example:\n"
            "  ;buybey @PlayerName Dynamite Belial\n\n"
            "The seller receives the listing price minus a 5% fee.\n"
            "You cannot buy your own listings."
        ),
        brief="Buy a Bey from another player 🛒",
    )
    @commands.cooldown(1, 5, commands.BucketType.user)
    @commands.max_concurrency(1, per=commands.BucketType.user, wait=False)
    async def buybey(self, ctx: commands.Context, seller: discord.Member, *, bey_name: str) -> None:
        if seller.id == ctx.author.id:
            return await ctx.send("❌ You can't buy your own listing!")
        if seller.bot:
            return await ctx.send("❌ You can't buy from a bot!")

        from utils.inventory import can_add as _inv_can_add

        class SaleRejected(Exception):
            pass

        def complete_sale(profiles: dict[str, dict]) -> dict:
            seller_profile = profiles[str(seller.id)]
            buyer_profile = profiles[str(ctx.author.id)]
            if MG.restricted(buyer_profile):
                raise SaleRejected(MG.timeout_message(buyer_profile))
            if MG.restricted(seller_profile):
                raise SaleRejected("seller_restricted")
            listings = seller_profile.get("marketplace_listings", [])
            listing = next(
                (item for item in listings
                 if item.get("bey_name", "").lower() == bey_name.lower()),
                None,
            )
            if listing is None:
                raise SaleRejected("sold")

            price = MG.parse_price(listing.get("price"))
            buyer_coins = int(buyer_profile.get("coins", 0))
            if not MG.valid_price(listing):
                raise SaleRejected("invalid")
            if buyer_coins < price:
                raise SaleRejected(f"coins:{price}:{buyer_coins}")
            if not _inv_can_add(buyer_profile):
                raise SaleRejected("full")

            fee = price // 20
            payout = price - fee
            listings.remove(listing)
            seller_profile["marketplace_listings"] = listings
            seller_profile["coins"] = int(seller_profile.get("coins", 0)) + payout
            buyer_profile["coins"] = buyer_coins - price
            if listing.get("component_bundle"):
                from utils.bey_components import attach_bey, EquipmentError
                try:
                    attach_bey(buyer_profile, listing["component_bundle"])
                except EquipmentError as exc:
                    raise SaleRejected(f"components:{exc}") from exc
            else:
                buyer_profile.setdefault("inventory", []).append(listing["bey_name"])
            bump_shop_rewards_revision(seller_profile)
            bump_shop_rewards_revision(buyer_profile)
            return {"listing": dict(listing), "price": price, "payout": payout}

        try:
            sale = await mutate_users(
                [seller.id, ctx.author.id], complete_sale
            )
        except SaleRejected as exc:
            reason = str(exc)
            if reason.startswith("🛑"):
                return await ctx.send(reason)
            if reason in ("sold", "seller_restricted"):
                return await ctx.send(
                    f"❌ **{bey_name}** is no longer available. Check `;marketplace`."
                )
            if reason == "full":
                from utils.inventory import full_message
                buyer_profile = await get_user(ctx.author.id)
                return await ctx.send(full_message(buyer_profile, bey_name))
            if reason.startswith("coins:"):
                _, price_text, coins_text = reason.split(":")
                price, buyer_coins = int(price_text), int(coins_text)
                return await ctx.send(
                    f"❌ This Bey costs **{MG.format_price(price)} coins** but you only have "
                    f"**{MG.format_price(buyer_coins)}**. Short by **{MG.format_price(price - buyer_coins)} coins**."
                )
            if reason.startswith("components:"):
                return await ctx.send(f"❌ {reason.split(':', 1)[1]}")
            logger.error("Rejected invalid marketplace listing from seller %s", seller.id)
            return await ctx.send("❌ This listing is invalid and cannot be purchased.")

        self._invalidate_market()
        listing = sale["listing"]
        price = sale["price"]
        seller_payout = sale["payout"]

        bey_data   = load_beyblades().get(listing["bey_name"], {})
        rarity     = bey_data.get("rarity", "Common")
        r_emoji    = RARITY_EMOJIS.get(rarity, "⚪")

        embed = discord.Embed(
            title="🤝 Marketplace Sale!",
            description=(
                f"{ctx.author.mention} bought {r_emoji} **{listing['bey_name']}** "
                f"from {seller.mention} for **{MG.format_price(price)} coins**!\n\n"
                f"💰 {ctx.author.display_name} paid: **{MG.format_price(price)} coins**\n"
                f"💸 {seller.display_name} received: **{MG.format_price(seller_payout)} coins** *(after 5% fee)*"
            ),
            color=discord.Color.green(),
        )
        await ctx.send(embed=embed)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ShopCog(bot))
    await bot.add_cog(BoosterCog(bot))
    await bot.add_cog(MarketplaceCog(bot))
