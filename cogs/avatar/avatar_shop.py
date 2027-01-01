"""
avatar_shop.py
--------------
Discord cog for avatar purchasing, pack opening, and inventory management.

Commands:
  ;avatarpacks / ;apacks    — View available avatar packs
  ;buypack <pack>           — Open an avatar pack (common/rare/epic/legendary/mlbb)
  ;myavatars                — View owned avatars
  ;equipavatar <id>         — Equip an owned avatar
  ;unequipavatar            — Remove equipped avatar
  ;avatarinfo <id>          — Inspect an avatar's stats

Rarities (lowest → highest):
  Common, Rare, Epic, Legendary, Mythic, Ultimate, Exclusive, MLBB

  Exclusive avatars are not pullable from any pack — they are event/reward
  cards. MLBB is a CLOSED crossover banner: only the mlbb pack can produce one,
  and the mlbb pack can produce nothing else. Argus and Dyrroth are Mobile
  Legends heroes and live on the MLBB banner with the rest of the crossover
  cast, which leaves Omega Prime and Cobra Titan as the Exclusive tier.

Pack pools:
  Common   → Common, Rare
  Rare     → Common, Rare, Epic
  Epic     → Common, Rare, Epic, Legendary, Mythic
  Legendary→ Common, Rare, Epic, Legendary, Mythic, Ultimate, Exclusive
  MLBB     → MLBB only

Pack guarantees (slot 1 = EXACT rarity guaranteed, slot 2 = random from pool):
  Common    — 1 guaranteed Common (exact)               — 50,000 coins
  Rare      — 1 guaranteed Rare (exact)                 — 100,000 coins
  Epic      — 1 guaranteed Epic (exact)                 — 175,000 coins
  Legendary — 1 guaranteed Legendary (exact)            — 300,000 coins
  MLBB      — both slots guaranteed MLBB                — 450,000 coins

Duplicate handling:
  Every pull gets a durable Keep/Sell decision. Keep adds a spare copy when
  already owned, with no refund. Sell pays the existing pack/rarity value.
"""

from __future__ import annotations

from utils.render_workers import render_card as _render_worker

import random
import asyncio
import logging
import time
from typing import Optional

log = logging.getLogger(__name__)

import discord
from discord.ext import commands

from .avatar_engine import avatar_engine
from .avatar_utils import (
    build_avatar_embed,
    is_renderable_image,
    rarity_sort_key,
    RARITY_EMOJI,
    RARITY_COLORS,
    is_bit_beast,
    skills_hidden,
    HIDDEN_SKILL_TEXT,
)


# ── Rarity ordering ───────────────────────────────────────────────────────────

RARITY_ORDER: list[str] = [
    "Common",
    "Rare",
    "Epic",
    "Legendary",
    # See the note in avatar_utils.RARITY_ORDER — the two lists must agree.
    "Blader",
    "Original Generation",
    "Bit Beast",
    "Mythic",
    "Ultimate",
    "Exclusive",
    "MLBB",
]

# Index for quick comparisons
_RARITY_RANK: dict[str, int] = {r: i for i, r in enumerate(RARITY_ORDER)}


def rarity_rank(rarity: str) -> int:
    return _RARITY_RANK.get(rarity, -1)


# ── Pack definitions ──────────────────────────────────────────────────────────

# Rarities each pack can pull from (slot 2 random pull)
PACK_POOL: dict[str, list[str]] = {
    "common":    ["Common", "Rare", "Epic"],
    "rare":      ["Common", "Rare", "Epic"],
    "epic":      ["Common", "Rare", "Epic", "Legendary", "Mythic"],
    # Exclusive is only reachable from the legendary pack, at the banner rate
    # set in PACK_RARITY_WEIGHT. Weight alone was not enough — _pull_from_pool
    # filters candidates by this pool first, so it also has to be listed here.
    "legendary": ["Common", "Rare", "Epic", "Legendary", "Mythic", "Ultimate",
                  "Exclusive"],
    # The MLBB banner is a CLOSED pool — MLBB and nothing else. Listing only
    # that rarity is what stops an MLBB pack handing back a Common, and equally
    # what stops the other four packs ever rolling an MLBB avatar, since every
    # pack filters candidates by this list before weights are applied.
    "mlbb":      ["MLBB"],
    # Burst banners are closed pools of Bladers from their debut season,
    # exactly like MLBB. `_build_rarity_map` only groups rarities that are in
    # the pack's own pool, so listing `Blader` here and nowhere else is the
    # initial containment: _pull_from_pool then filters the season.
    "season1":   ["Blader"],
    "season2":   ["Blader"],
    "season3":   ["Blader"],
    "original": ["Original Generation"],
    "bit_beast": ["Bit Beast"],
}

# Exact guaranteed rarity for slot 1
PACK_GUARANTEE: dict[str, Optional[str]] = {
    "common":    None,
    "rare":      "Rare",
    "epic":      "Epic",
    "legendary": "Legendary",
    "mlbb":      "MLBB",
    "season1":   "Blader",
    "season2":   "Blader",
    "season3":   "Blader",
    "original": "Original Generation",
    "bit_beast": "Bit Beast",
}

PACK_PRICE: dict[str, int] = {
    "common":    50_000,
    "rare":      100_000,
    "epic":      175_000,
    "legendary": 300_000,
    "mlbb":      450_000,
    "season1":   150_000,
    "season2":   150_000,
    "season3":   150_000,
    "original": 100_000,
    "bit_beast": 225_000,
}

PACK_DISPLAY: dict[str, str] = {
    "common":    "Common Pack",
    "rare":      "Rare Pack",
    "epic":      "Epic Pack",
    "legendary": "Legendary Pack",
    "mlbb":      "MLBB Pack",
    "season1":   "Beyblade Burst Season 1 Pack",
    "season2":   "Beyblade Burst Evolution Pack",
    "season3":   "Beyblade Burst Turbo Pack",
    "original": "Original Generation",
    "bit_beast": "Bit Beast",
}

# ── Duplicate refund rates (% of pack price returned per rarity) ──────────────

DUPE_REFUND_RATE: dict[str, float] = {
    "Common":    0.10,   # 10%
    "Rare":      0.15,   # 15%
    "Epic":      0.20,   # 20%
    "Legendary": 0.25,   # 25%
    "Mythic":    0.30,   # 30%
    "Ultimate":  0.40,   # 40%
    "Exclusive": 0.50,   # 50% (shouldn't happen via packs but included for safety)
    # 20% of 450,000 = 90,000 per duplicate.
    #
    # This was 60%, which was indefensible once you notice the refund is paid
    # PER PULL and the MLBB pack pulls twice: two duplicates returned
    # 18,000,000 on a 15,000,000 pack. With only six cards on the banner, a
    # player who owned most of them could open packs at a profit — the pack
    # stopped being a purchase and became a coin printer.
    #
    # At 20% the worst case is 180,000 back on 450,000 spent, so a bad
    # pull still hurts without ever paying.
    "MLBB":      0.20,   # 20%
    # 20% of 150,000 = 30,000. Eight cards on a closed banner means duplicates
    # arrive quickly, and the refund is what stops a late pack feeling wasted.
    "Blader":    0.20,
    "Original Generation": 0.0,
    "Bit Beast": 0.20,
}

ORIGINAL_PACK_COOLDOWN = 48 * 60 * 60
ORIGINAL_PACK_FIRST_PRICE = 50_000


def original_pack_price(profile: dict) -> int:
    return PACK_PRICE["original"] if profile.get("original_generation_pack_bought_at") else ORIGINAL_PACK_FIRST_PRICE


def original_pack_ready_at(profile: dict) -> float:
    return float(profile.get("original_generation_pack_bought_at", 0) or 0) + ORIGINAL_PACK_COOLDOWN

# ── Pack emoji ────────────────────────────────────────────────────────────────

PACK_EMOJI: dict[str, str] = {
    "common":    "⚪",
    "rare":      "🔵",
    "epic":      "🟣",
    "legendary": "🟡",
    "mlbb":      "🌟",
    "season1":   "🏫",
    "season2":   "🌍",
    "season3":   "⚡",
    "original": "🐉",
    "bit_beast": "🐉",
}


# ── Helper: weighted random pull from a rarity pool ───────────────────────────

# Pull weights per rarity, per pack (higher = more likely)
# Slot 2 random pull uses these. Slot 1 is always exact rarity, no weights needed.
PACK_RARITY_WEIGHT: dict[str, dict[str, int]] = {
    "common": {
        "Common":    850,   # ~85%
        "Rare":      120,   # ~12%
        "Epic":       30,   # ~3%
        "Exclusive":   0,
    },
    "rare": {
        "Common":    500,   # ~58.8%
        "Rare":      250,   # ~29.4%
        "Epic":      100,   # ~11.8%
        "Exclusive": 0,
    },
    "epic": {
        "Common":    500,   # ~61.3%
        "Rare":      250,   # ~30.7%
        "Epic":      100,   # ~12.3%
        "Legendary": 40,    # ~4.9%
        "Mythic":    15,    # ~1.8%
        "Exclusive": 0,
    },
    "legendary": {
        "Common":    500,   # ~58.4%
        "Rare":      250,   # ~29.2%
        "Epic":      100,   # ~11.7%
        "Legendary": 40,    # ~4.7%
        "Mythic":    28,    # ~3.0%  ← tuned
        "Ultimate":  5,     # ~0.6%
        # Exclusive was 0 in every pack, so Omega Prime had never been
        # obtainable. The limited banner avatars need a real (tiny) rate:
        # 1 in 923 total weight ~= 0.108%, i.e. the 0.001 draw chance.
        "Exclusive": 1,     # ~0.1%
    },
    # A closed banner: MLBB is the only rarity in the pool, so both slots can
    # only ever produce an MLBB avatar. An MLBB pack that could return a
    # Common would be indefensible.
    "mlbb": {
        "MLBB": 1000,
    },
    # Season banners: one closed tier, equal odds within each season. They are all the
    # same power by design, so there is nothing to weight.
    "season1": {
        "Blader": 1000,
    },
    "season2": {"Blader": 1000},
    "season3": {"Blader": 1000},
    "original": {"Original Generation": 1000},
    "bit_beast": {"Bit Beast": 1000},
}

# How many avatars a pack hands over. This was a hardcoded `if pack != "common"`
# inside `buy_pack`, which meant `;avatarpacks` said "Each pack gives 2 avatars"
# above a Common pack that gives one — and a second single-pull pack had nowhere
# to say so.
PACK_PULLS: dict[str, int] = {
    "common":    1,
    "rare":      2,
    "epic":      2,
    "legendary": 2,
    "mlbb":      2,
    "season1":   1,
    "season2":   1,
    "season3":   1,
    "original": 1,
    "bit_beast": 1,
}

# Optional purchase requirements. All current banners are available to every
# player; Original Generation retains its separate purchase cooldown.
PACK_REQUIRES: dict[str, tuple] = {}


def _pull_from_pool(
    pack: str,
    pool: list[str],
    avatars_by_rarity: dict[str, list[dict]],
    exact_rarity: str | None = None,
) -> dict | None:
    """
    Pick one avatar from the rarity pool.
    - If exact_rarity is set, pick only from that rarity (slot 1 guarantee).
    - Otherwise, weighted random across the full pool using per-pack weights (slot 2).
    Returns None if no eligible avatars exist.
    """
    season = {"season1": 1, "season2": 2, "season3": 3}.get(pack)
    if season:
        # Existing eight cards predate season metadata and belong to Season 1.
        avatars_by_rarity = {
            rarity: [av for av in cards if av.get("burst_season", 1) == season]
            for rarity, cards in avatars_by_rarity.items()
        }
    if exact_rarity is not None:
        candidates = avatars_by_rarity.get(exact_rarity, [])
        return random.choice(candidates) if candidates else None

    weight_table = PACK_RARITY_WEIGHT.get(pack, {})
    eligible_rarities = [
        r for r in pool
        if r in avatars_by_rarity
        and avatars_by_rarity[r]
        and weight_table.get(r, 0) > 0
    ]

    if not eligible_rarities:
        return None

    weights = [weight_table.get(r, 1) for r in eligible_rarities]
    chosen_rarity = random.choices(eligible_rarities, weights=weights, k=1)[0]
    return random.choice(avatars_by_rarity[chosen_rarity])


# ── Skills info button ────────────────────────────────────────────────────────

class AvatarSkillsView(discord.ui.View):
    """Mobile-friendly detail page for an avatar's signature skills."""

    def __init__(self, avatar: dict, *, active_slot: int = 0,
                 skill_levels: dict | None = None, timeout: float = 180,
                 details_embed: discord.Embed | None = None):
        super().__init__(timeout=timeout)
        self.avatar = avatar
        self.active_slot = active_slot
        self.skill_levels = skill_levels or {}
        self.details_embed = details_embed
        if details_embed is None:
            self.remove_item(self.show_details)
        if not avatar.get("skills") or skills_hidden(avatar):
            self.remove_item(self.show_skills)

    @discord.ui.button(label="Details", style=discord.ButtonStyle.secondary)
    async def show_details(self, interaction: discord.Interaction,
                           button: discord.ui.Button) -> None:
        await interaction.response.send_message(embed=self.details_embed, ephemeral=True)

    @discord.ui.button(label="Skills", emoji="⚡",
                       style=discord.ButtonStyle.primary)
    async def show_skills(self, interaction: discord.Interaction,
                          button: discord.ui.Button) -> None:
        from . import avatar_skills as AS
        from .avatar_skill_display import skill_description, skill_level, skill_stat_text

        av = self.avatar
        if skills_hidden(av):
            return await interaction.response.send_message(HIDDEN_SKILL_TEXT, ephemeral=True)
        rarity = av.get("rarity", "Common")
        emoji = RARITY_EMOJI.get(rarity, "⚪")
        embed = discord.Embed(
            title=f"{emoji} {av['name']} — Skills",
            description=(
                "Activate skills during battle. Start at 0 energy; gain 20 per round. One skill per round."
                if av.get("active_battle_skills")
                else "Activate skills with the **Blader Skill** button. Each listed energy cost buys a 2-round skill window."
            ),
            color=RARITY_COLORS.get(rarity, 0xAAAAAA),
        )

        skills = av.get("skills") or []
        for slot, skill in enumerate(skills, 1):
            selected = (
                "▫️ Active battle skill"
                if av.get("active_battle_skills")
                else ("✅ Boss Battle pick" if slot == self.active_slot else "▫️ Battle skill")
            )
            level = skill_level(av, self.skill_levels, slot)
            embed.add_field(
                name=(f"{selected}  •  {slot}. {skill.get('name', 'Skill')} "
                      f"• {skill.get('energy_cost', AS.skill_cost(slot))}⚡ • Lv{level}"),
                value=skill_description(av, slot, level) + '\n' + skill_stat_text(av, level),
                inline=False,
            )

        image = av.get("image", "")
        if image.startswith(("http://", "https://")) and is_renderable_image(image):
            embed.set_thumbnail(url=image)
        embed.set_footer(
            text=(
                "Use the Avatar Skill battle button. Ultimate: once per battle."
                if av.get("active_battle_skills")
                else "In PvP/Story: use the Blader Skill battle button • Boss Battles only: ;askill <1-3>"
            )
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)


# ── Cog ───────────────────────────────────────────────────────────────────────

class AvatarShop(commands.Cog, name="Avatar"):
    """Buy and manage your battle avatars."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    # ── Storage helpers (JSON flat-file) ──────────────────────────────────────

    async def _get_player_coins(self, player_id: int) -> int:
        from utils.database import get_user
        return (await get_user(player_id)).get("coins", 0)

    async def _deduct_coins(self, player_id: int, amount: int) -> None:
        from utils.database import get_user, update_user
        profile = await get_user(player_id)
        profile["coins"] = max(0, profile.get("coins", 0) - amount)
        await update_user(player_id, profile)

    async def _add_coins(self, player_id: int, amount: int) -> None:
        from utils.database import mutate_user
        def add(profile):
            profile['coins'] = int(profile.get('coins', 0)) + amount
        await mutate_user(player_id, add)

    def _player_owns(self, player_id: int, avatar_id: str) -> bool:
        from utils.database import player_owns_avatar
        return player_owns_avatar(player_id, avatar_id)

    def _add_to_inventory(self, player_id: int, avatar_id: str) -> bool:
        from utils.database import add_avatar_to_inventory
        return add_avatar_to_inventory(player_id, avatar_id)

    def _get_owned_avatar_ids(self, player_id: int) -> list[str]:
        from utils.database import get_avatar_inventory
        return get_avatar_inventory(player_id)

    async def _get_equipped_id(self, player_id: int) -> str | None:
        from utils.database import get_equipped_avatar
        return await get_equipped_avatar(player_id)

    async def _get_equipped_bit_beast_id(self, player_id: int) -> str | None:
        from utils.database import get_equipped_bit_beast
        return await get_equipped_bit_beast(player_id)

    # ── Pack internals ────────────────────────────────────────────────────────

    def _build_rarity_map(self, pool: list[str]) -> dict[str, list[dict]]:
        """Group all pullable non-Exclusive avatars by rarity, filtered to pool.

        This is the single choke point every pack pull goes through
        (`_pull_from_pool` only ever reads this map), so the limited-time gate
        belongs here rather than at the two call sites.

        `avatar_is_available` had been written and never called — a limited
        avatar stayed pullable forever, which meant `limited` was decoration.
        """
        from cogs.avatar.avatar_engine import avatar_is_available
        result: dict[str, list[dict]] = {r: [] for r in pool}
        for av in avatar_engine.get_all_avatars():
            if av["rarity"] in result and av["rarity"] != "Exclusive" \
                    and avatar_is_available(av):
                result[av["rarity"]].append(av)
        return result

    def _resolve_avatar_query(self, query: str) -> dict | None:
        """Resolve an avatar by ID or name (exact then partial)."""
        q = query.strip().lower()
        # Exact ID
        avatar = avatar_engine.get_avatar(q)
        if avatar:
            return avatar
        all_avatars = avatar_engine.get_all_avatars()
        # Exact name
        avatar = next((a for a in all_avatars if a["name"].lower() == q), None)
        if avatar:
            return avatar
        # Partial name — only if unambiguous
        matches = [a for a in all_avatars if q in a["name"].lower()]
        if len(matches) == 1:
            return matches[0]
        return None  # ambiguous or not found

    def _ambiguous_matches(self, query: str) -> list[dict]:
        """Return multiple partial-name matches (for disambiguation)."""
        q = query.strip().lower()
        return [a for a in avatar_engine.get_all_avatars() if q in a["name"].lower()]

    async def _resolve_pull(
        self,
        player_id: int,
        avatar: dict,
        pack_price: int,
    ) -> tuple[str, int]:
        """Queue an independent decision; Keeping never refunds duplicates."""
        from utils.database import mutate_user
        from .avatar_rewards import enqueue
        value = int(pack_price * DUPE_REFUND_RATE.get(avatar['rarity'], .10))
        await mutate_user(player_id, lambda p: enqueue(p, avatar['id'], sell_value=value))
        return f"**{avatar['name']}** — Keep/Sell decision pending (`;avatarrewards`).", 0

    # ── Commands ──────────────────────────────────────────────────────────────

    @commands.command(name="avatar", aliases=["av", "blader", "bitbeast"])
    async def avatar_main(self, ctx: commands.Context) -> None:
        """Blader & Bit Beast system overview — quick reference for commands."""
        player_id   = ctx.author.id
        from utils.database import get_user
        prof = await get_user(player_id)
        equipped_id = prof.get("equipped_avatar")
        equipped_bb_id = prof.get("equipped_bit_beast")
        owned_count = len(prof.get("avatar_inventory") or [])
        coins = prof.get("coins", 0)

        equipped_blader_text = "None"
        if equipped_id:
            av = avatar_engine.get_avatar(equipped_id)
            if av:
                emoji = RARITY_EMOJI.get(av["rarity"], "⚪")
                equipped_blader_text = f"{emoji} **{av['name']}**"

        equipped_bb_text = "None"
        if equipped_bb_id:
            bb = avatar_engine.get_avatar(equipped_bb_id)
            if bb:
                emoji = RARITY_EMOJI.get(bb["rarity"], "🐉")
                equipped_bb_text = f"{emoji} **{bb['name']}**"

        embed = discord.Embed(
            title="🎭 Blader & Bit Beast System",
            description=(
                "Equip a Blader and Bit Beast to gain passive bonuses and in-battle skills.\n"
                f"You own **{owned_count}** card(s).\n"
                f"👤 **Blader**: {equipped_blader_text}\n"
                f"🐉 **Bit Beast**: {equipped_bb_text}\n"
                "*(Both can be equipped simultaneously!)*"
            ),
            color=0xE67E22,
        )
        embed.add_field(
            name="🛒 Browse & Buy",
            value=(
                "`;ainfo` — Your equipped avatar\n"
                "`;avatarinfo <id>` / `;ainfo <name or id>` — Inspect a card"
            ),
            inline=False,
        )
        embed.add_field(
            name="🎴 Packs",
            value=(
                "`;avatarpacks` / `;apacks` — View packs & prices\n"
                "`;buypack <type>` / `;bpack <type>` — Open a pack\n"
                "Pack types: `common` • `rare` • `epic` • `legendary` • `season1` • `season2` • `season3` • `original` • `bit_beast` • `mlbb`"
            ),
            inline=False,
        )
        embed.add_field(
            name="⚙️ Manage",
            value=(
                "`;myavatars` / `;bladers` / `;bitbeasts` — View your collection\n"
                "`;equipblader <name>` • `;unequipblader` — Manage Blader\n"
                "`;equipbitbeast <name>` • `;unequipbitbeast` — Manage Bit Beast\n"
                "`;equipavatar <name>` — Smart equip to matching slot"
            ),
            inline=False,
        )
        embed.set_footer(text=f"Balance: {coins:,} coins")
        await ctx.send(embed=embed)

    @commands.command(name="avatarpacks", aliases=["apacks"])
    async def avatar_packs(self, ctx: commands.Context) -> None:
        """View available avatar packs and their contents."""
        embed = discord.Embed(
            title="🎴 Avatar Packs",
            description=(
                "Slot 1 is the **guaranteed** pull. Slot 2, where a pack has "
                "one, is random from the pool.\n"
                "Keep stores a feeding copy without a refund. Sell pays the displayed value.\n\n"
                "Use `;buypack <pack>` to open one."
            ),
            color=0x3498DB,
        )
        # Read once for the lock states below rather than per pack.
        from utils.database import get_user as _get_user
        _profile = await _get_user(ctx.author.id)

        # Derived from the tables the pack opener actually reads, not a
        # hand-written list. The hardcoded version had drifted twice over: the
        # MLBB banner was missing entirely — a 15,000,000 pack that `;packs`
        # never mentioned — and its refund percentages were frozen at values
        # DUPE_REFUND_RATE no longer held. Anything listed here is now, by
        # construction, what the pack will really do.
        for pack_key in PACK_PRICE:
            emoji = PACK_EMOJI.get(pack_key, "🎴")
            price = PACK_PRICE[pack_key]
            if pack_key == "original":
                price = original_pack_price(_profile)
            guar = PACK_GUARANTEE.get(pack_key)
            # Only rarities a pull can REACH. `_build_rarity_map` drops
            # Exclusive outright, so listing it advertised a tier — and a 50%
            # refund — that no pack has ever been able to produce.
            pool = [r for r in PACK_POOL.get(pack_key, []) if r != "Exclusive"]
            if not pool:
                pool = list(PACK_POOL.get(pack_key, []))

            if guar and len(set(pool)) == 1 and pool[0] == guar:
                guarantee = (f"both pulls **{guar}**" if PACK_PULLS.get(pack_key, 2) > 1 else f"1× guaranteed **{guar}**")     # a closed banner
            elif guar:
                guarantee = f"1× guaranteed **{guar}** (exact)"
            else:
                guarantee = "no guaranteed rarity"

            rates = [DUPE_REFUND_RATE.get(r, 0.10) for r in pool] or [0.10]
            lo, hi = min(rates), max(rates)
            # The coin value matters far more than the percentage at these
            # prices — "20%" of a pack is not always a number anyone
            # converts in their head while deciding whether to buy.
            if lo == hi:
                refund = f"{lo:.0%}  ({int(price * lo):,} coins)"
            else:
                refund = (f"{lo:.0%}–{hi:.0%}  ({int(price * lo):,}–"
                          f"{int(price * hi):,} coins)")

            pulls = PACK_PULLS.get(pack_key, 2)
            _gate = PACK_REQUIRES.get(pack_key)
            locked = bool(_gate) and not _gate[0](_profile)
            last_line = (_gate[1](_profile) if locked
                         else f"`;buypack {pack_key}`")

            embed.add_field(
                name=(f"{'🔒 ' if locked else ''}{emoji} "
                      f"{PACK_DISPLAY[pack_key]}  —  {price:,} coins"),
                value=(
                    f"**Pulls:** {pulls}\n"
                    f"**Guarantee:** {guarantee}\n"
                    f"**Pool:** {', '.join(pool)}" + (f" · Season {pack_key[-1]}" if pack_key in ("season1", "season2", "season3") else "") + "\n"
                    f"**Manual sell value:** {refund} per avatar\n"
                    + ("**Price:** 50,000 first purchase; 100,000 thereafter\n**Purchase cooldown:** 48 hours\n" if pack_key == "original" else "")
                    + f"{last_line}"
                ),
                inline=False,
            )

        embed.add_field(
            name="💎 Exclusive Avatars",
            value=(
                "Exclusive avatars **cannot be pulled from packs**.\n"
                "They are obtained through events, quests, and special rewards only.\n"
                "*(Argus and Dyrroth are MLBB heroes — they moved to the "
                "🌟 MLBB banner and are pullable from `;buypack mlbb`.)*"
            ),
            inline=False,
        )

        coins = await self._get_player_coins(ctx.author.id)
        embed.set_footer(text=f"Your balance: {coins:,} coins")
        await ctx.send(embed=embed)

    @commands.command(name="buypack", aliases=["bpack", "openpack"])
    @commands.max_concurrency(1, per=commands.BucketType.user, wait=False)
    async def buy_pack(self, ctx: commands.Context, pack: str = "standard") -> None:
        """Open an avatar pack. Usage: ;buypack <common|rare|epic|legendary>"""
        pack = pack.lower()
        pack = {"evolution": "season2", "god": "season2", "turbo": "season3", "cho-z": "season3", "original_generation": "original", "og": "original", "bitbeast": "bit_beast", "bit beast": "bit_beast", "bit-beast": "bit_beast", "bit": "bit_beast", "bb": "bit_beast"}.get(pack, pack)

        if pack not in PACK_PRICE:
            valid = ", ".join(PACK_PRICE.keys())
            await ctx.send(
                f"❌ Unknown pack `{pack}`. Valid packs: `{valid}`."
            )
            return

        player_id = ctx.author.id
        price     = PACK_PRICE[pack]

        if pack == "original":
            from utils.database import get_user
            profile = await get_user(player_id)
            price = original_pack_price(profile)
            ready_at = original_pack_ready_at(profile)
            if time.time() < ready_at:
                await ctx.send(
                    f"⏳ Original Generation has a **48-hour purchase cooldown**. "
                    f"You can buy again <t:{int(ready_at)}:R>.")
                return

        # The gate comes BEFORE the balance check and long before any coins
        # move. A locked pack that took the money and then refused would be
        # the worst possible ordering, and refunding after the fact is a
        # second write that can fail on its own.
        gate = PACK_REQUIRES.get(pack)
        if gate:
            from utils.database import get_user
            profile = await get_user(player_id)
            allowed, reason = gate
            if not allowed(profile):
                await ctx.send(reason(profile))
                return

        coins     = await self._get_player_coins(player_id)

        if coins < price:
            shortfall = price - coins
            await ctx.send(
                f"❌ Not enough coins for a **{PACK_DISPLAY[pack]}**.\n"
                f"Cost: {price:,} coins | You have: {coins:,} coins | "
                f"Need: {shortfall:,} more."
            )
            return

        pool = PACK_POOL[pack]
        guarantee = PACK_GUARANTEE[pack]
        rarity_map = self._build_rarity_map(pool)
        pulls = [_pull_from_pool(pack, pool, rarity_map, exact_rarity=guarantee)]
        if PACK_PULLS.get(pack, 2) > 1:
            pulls.append(_pull_from_pool(pack, pool, rarity_map, exact_rarity=None))
        pulls = [av for av in pulls if av is not None]
        if not pulls:
            return await ctx.send('No avatars are available. Nothing was charged.')

        from utils.database import mutate_user
        from .avatar_rewards import enqueue, present
        from .avatar_progress import PurchaseError
        purchase_id = str(ctx.message.id)
        def purchase(profile):
            # Retry of the same command cannot pay for or create rewards twice.
            ids = [f'pack:{purchase_id}:{i}' for i in range(len(pulls))]
            existing = profile.get('avatar_rewards', {})
            if all(rid in existing for rid in ids):
                return [dict(existing[rid]) for rid in ids]
            cost = original_pack_price(profile) if pack == 'original' else PACK_PRICE[pack]
            if pack == 'original' and time.time() < original_pack_ready_at(profile):
                raise PurchaseError('Original Generation has a 48-hour purchase cooldown.')
            if gate and not gate[0](profile):
                raise PurchaseError(gate[1](profile))
            if int(profile.get('coins', 0)) < cost:
                raise PurchaseError(f'This pack costs {cost:,} Beycoins.')
            profile['coins'] = int(profile.get('coins', 0)) - cost
            if pack == 'original':
                profile['original_generation_pack_bought_at'] = time.time()
            return [enqueue(profile, av['id'], reward_id=rid, channel_id=ctx.channel.id,
                sell_value=int(cost * DUPE_REFUND_RATE.get(av['rarity'], .10)))
                for rid, av in zip(ids, pulls)]
        try:
            rewards = await mutate_user(player_id, purchase)
        except PurchaseError as exc:
            return await ctx.send(str(exc))
        await ctx.send(f"{PACK_DISPLAY[pack]} opened! Choose Keep or Sell for each avatar.")
        for reward in rewards:
            if reward['state'] == 'pending':
                try:
                    await present(self.bot, player_id, reward, ctx.channel)
                except Exception:
                    log.exception('Pack decision delivery failed; reward worker will recover it')

    @commands.command(name="avatarinfo", aliases=["ainfo"])
    async def avatar_info(self, ctx: commands.Context, *, query: Optional[str] = None) -> None:
        """View your equipped avatar, or look up an avatar by name or ID."""
        equipped_id = await self._get_equipped_id(ctx.author.id)
        if not query or not query.strip():
            avatar = avatar_engine.get_avatar(equipped_id) if isinstance(equipped_id, str) else None
            if not avatar:
                await ctx.send(
                    "You don't have an available avatar equipped. "
                    "Use `;myavatars` and `;equipavatar <id>` to equip one, "
                    "or `;ainfo <name or id>` to inspect an avatar."
                )
                return
        else:
            avatar = self._resolve_avatar_query(query)
        if not avatar:
            matches = self._ambiguous_matches(query)
            if len(matches) > 1:
                names = ", ".join(f"**{a['name']}**" for a in matches[:5])
                await ctx.send(f"❌ Multiple matches for `{query}`: {names}. Be more specific.")
            else:
                await ctx.send(f"❌ No avatar found matching `{query}`.")
            return

        owned_ids   = await asyncio.to_thread(self._get_owned_avatar_ids, ctx.author.id)

        owned    = avatar["id"] in owned_ids
        equipped = avatar["id"] == equipped_id

        # Level comes from the VIEWER's profile, so ;ainfo shows their copy of
        # the card rather than the card in the abstract.
        lvl, skill_lvls, active_slot, stars = 1, {}, 0, 1
        if owned or equipped:
            try:
                from utils.database import get_user
                from . import avatar_progress as AP
                from . import avatar_skills as AS
                prof = await get_user(ctx.author.id)
                lvl = AP.card_level(prof, avatar["id"])
                from . import avatar_collection as AC
                stars = AC.stars(prof, avatar["id"])
                skill_lvls = AP.card_entry(prof, avatar["id"]).get("skills") or {}
                # PvP and Story activate Blader skills in-battle rather than
                # pre-selecting one on ;ainfo, so no slot is highlighted here.
                active_slot = 0
            except Exception:                            # noqa: BLE001
                pass

        embed = build_avatar_embed(
            avatar,
            owned=owned,
            equipped=equipped,
            level=lvl,
            skill_levels=skill_lvls,
            active_skill_slot=active_slot,
            compact=True,
        )

        # Keep the full textual details and signature-skills controls. The
        # authored image is a presentation layer, never a source of bonuses.
        card = None
        try:
            from utils.avatar_info_card import render_avatar_info_card, resolve_avatar_image_url
            render_avatar = dict(avatar)
            render_avatar["image"] = await resolve_avatar_image_url(self.bot, avatar.get("image"))
            buf = await _render_worker(
                render_avatar_info_card, render_avatar, owned=owned, equipped=equipped,
                level=lvl, skill_levels=skill_lvls, active_skill_slot=active_slot, stars=stars,
                feeding_progress=AC.stages(prof, avatar['id']) if owned else 0)
            if buf is not None:
                card = discord.File(buf, filename="ainfo.jpg")
        except Exception:
            # The established embed still works if Pillow/artwork is missing.
            log.exception("Avatar info card attachment failed; using existing embed")
        from .avatar_progression_ui import ProgressionView, progression_embed
        if owned:
            prof = await get_user(ctx.author.id)
            view = ProgressionView(ctx.author.id, avatar, prof, bot=self.bot)
            msg = await ctx.send(view=view, **({'file': card} if card is not None else
                                 {'embed': progression_embed(prof, avatar)}))
            view.message = msg
        elif card is not None:
            await ctx.send(file=card, view=AvatarSkillsView(
                avatar, active_slot=active_slot, skill_levels=skill_lvls, details_embed=embed))
        elif avatar.get('skills'):
            await ctx.send(embed=embed, view=AvatarSkillsView(
                avatar, active_slot=active_slot, skill_levels=skill_lvls))
        else:
            await ctx.send(embed=embed)

    # `;buyavatar` / `;buya` removed on request. Avatars now come from packs,
    # events and quests only — direct purchase was the one path that bypassed
    # the banner entirely, which made every pack price a suggestion. The
    # `price` field stays in the data: it is still shown on cards and read by
    # the shop listing, it simply is no longer a way to buy.

    @commands.command(name="myavatars", aliases=["avatars", "myav", "avinv", "bladers", "mybladers", "bitbeasts", "mybitbeasts"])
    async def my_avatars(self, ctx: commands.Context) -> None:
        """View your owned Bladers and Bit Beasts."""
        player_id   = ctx.author.id
        from utils.database import get_user
        prof = await get_user(player_id)
        owned_ids = prof.get("avatar_inventory") or []
        equipped_blader_id = prof.get("equipped_avatar")
        equipped_bb_id = prof.get("equipped_bit_beast")

        if not owned_ids:
            await ctx.send(
                "You don't own any Bladers or Bit Beasts yet. "
                "Use `;avatarpacks` to open packs."
            )
            return

        owned_avatars = sorted(
            [a for a in avatar_engine.get_all_avatars() if a["id"] in owned_ids],
            key=rarity_sort_key,
            reverse=True,
        )

        eq_blader_name = "None"
        if equipped_blader_id:
            b_card = avatar_engine.get_avatar(equipped_blader_id)
            if b_card:
                eq_blader_name = f"**{b_card['name']}**"

        eq_bb_name = "None"
        if equipped_bb_id:
            bb_card = avatar_engine.get_avatar(equipped_bb_id)
            if bb_card:
                eq_bb_name = f"**{bb_card['name']}**"

        embed = discord.Embed(
            title=f"👤 {ctx.author.display_name}'s Bladers & Bit Beasts",
            description=f"👤 **Blader**: {eq_blader_name}\n🐉 **Bit Beast**: {eq_bb_name}\n*(Both can be equipped simultaneously!)*",
            color=0x9B59B6,
        )

        bladers = [a for a in owned_avatars if not is_bit_beast(a)]
        bit_beasts = [a for a in owned_avatars if is_bit_beast(a)]

        if bladers:
            lines = []
            for av in bladers:
                emoji = RARITY_EMOJI.get(av["rarity"], "⚪")
                status = " ✅ [Equipped]" if av["id"] == equipped_blader_id else ""
                lines.append(f"{emoji} **{av['name']}**{status} — `{av['id']}` ({av['rarity']})")
            embed.add_field(name="👤 Bladers", value="\n".join(lines[:15]), inline=False)

        if bit_beasts:
            lines = []
            for av in bit_beasts:
                emoji = RARITY_EMOJI.get(av["rarity"], "🐉")
                status = " ✅ [Equipped]" if av["id"] == equipped_bb_id else ""
                lines.append(f"{emoji} **{av['name']}**{status} — `{av['id']}` ({av['rarity']})")
            embed.add_field(name="🐉 Bit Beasts", value="\n".join(lines[:15]), inline=False)

        embed.set_footer(text=";equipblader <name> • ;equipbitbeast <name> • ;equipavatar <name>")
        await ctx.send(embed=embed)

    @commands.command(name="equipavatar", aliases=["equipa"])
    async def equip_avatar(self, ctx: commands.Context, *, query: str) -> None:
        """Equip an avatar (Blader or Bit Beast) by name or ID."""
        avatar = self._resolve_avatar_query(query)
        if not avatar:
            matches = self._ambiguous_matches(query)
            if len(matches) > 1:
                names = ", ".join(f"**{a['name']}**" for a in matches[:5])
                await ctx.send(f"❌ Multiple matches for `{query}`: {names}. Be more specific.")
            else:
                await ctx.send(f"❌ No avatar found matching `{query}`.")
            return

        success, msg = await avatar_engine.equip(ctx.author.id, avatar["id"])
        emoji = "✅" if success else "❌"
        await ctx.send(f"{emoji} {msg}")

    @commands.command(name="unequipavatar", aliases=["unequipa"])
    async def unequip_avatar(self, ctx: commands.Context) -> None:
        """Remove your currently equipped avatar."""
        success, msg = await avatar_engine.unequip(ctx.author.id)
        emoji = "✅" if success else "❌"
        await ctx.send(f"{emoji} {msg}")

    @commands.command(name="equipblader", aliases=["equipb"])
    async def equip_blader(self, ctx: commands.Context, *, query: str) -> None:
        """Equip a Blader card."""
        avatar = self._resolve_avatar_query(query)
        if not avatar:
            matches = self._ambiguous_matches(query)
            if len(matches) > 1:
                names = ", ".join(f"**{a['name']}**" for a in matches[:5])
                await ctx.send(f"❌ Multiple matches for `{query}`: {names}. Be more specific.")
            else:
                await ctx.send(f"❌ No Blader found matching `{query}`.")
            return
        if is_bit_beast(avatar):
            await ctx.send(f"❌ **{avatar['name']}** is a Bit Beast! Use `;equipbitbeast {avatar['name']}` instead.")
            return
        success, msg = await avatar_engine.equip_blader(ctx.author.id, avatar["id"])
        emoji = "✅" if success else "❌"
        await ctx.send(f"{emoji} {msg}")

    @commands.command(name="unequipblader", aliases=["unequipb"])
    async def unequip_blader(self, ctx: commands.Context) -> None:
        """Unequip your Blader card."""
        success, msg = await avatar_engine.unequip_blader(ctx.author.id)
        emoji = "✅" if success else "❌"
        await ctx.send(f"{emoji} {msg}")

    @commands.command(name="equipbitbeast", aliases=["equipbb"])
    async def equip_bit_beast(self, ctx: commands.Context, *, query: str) -> None:
        """Equip a Bit Beast card."""
        avatar = self._resolve_avatar_query(query)
        if not avatar:
            matches = self._ambiguous_matches(query)
            if len(matches) > 1:
                names = ", ".join(f"**{a['name']}**" for a in matches[:5])
                await ctx.send(f"❌ Multiple matches for `{query}`: {names}. Be more specific.")
            else:
                await ctx.send(f"❌ No Bit Beast found matching `{query}`.")
            return
        if not is_bit_beast(avatar):
            await ctx.send(f"❌ **{avatar['name']}** is a Blader! Use `;equipblader {avatar['name']}` instead.")
            return
        success, msg = await avatar_engine.equip_bit_beast(ctx.author.id, avatar["id"])
        emoji = "✅" if success else "❌"
        await ctx.send(f"{emoji} {msg}")

    @commands.command(name="unequipbitbeast", aliases=["unequipbb"])
    async def unequip_bit_beast(self, ctx: commands.Context) -> None:
        """Unequip your Bit Beast card."""
        success, msg = await avatar_engine.unequip_bit_beast(ctx.author.id)
        emoji = "✅" if success else "❌"
        await ctx.send(f"{emoji} {msg}")


# ── Setup ─────────────────────────────────────────────────────────────────────

async def setup(bot: commands.Bot) -> None:
    avatar_engine.load()
    await bot.add_cog(AvatarShop(bot))
