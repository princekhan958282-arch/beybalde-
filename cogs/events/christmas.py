"""cogs/events/christmas.py — Winter Stadium 2026 Christmas Event Cog.

Features (Dec 24–28, 2026 IST + 48h Shop Grace Period until Dec 30 23:59 IST):
  • Snowflakes ❄️ & Mystery Present Boxes 🎁 earned from existing battle/spawn/stamina hooks
  • 5-Day Advent Calendar (;xmas claim) with Winter Stadium ;info Card finale on Day 5
  • Festive Event Shop (;xmas shop / ;xmas buy) with exclusive Midnight Winter & Gold Profile Card
  • Falling Present Drops on natural beycord_spawn_cycle events (25%, 15m CD, 2m expiry)
  • Frost Dragoon Co-op Holiday Raid Boss (30s CD, 12h auto-spawn, 2h window, scales HP)
  • Secret Santa Gifting (;xmas gift @user <present|snowflakes> <amount>)
  • Holiday announcement & admin controls (;xmas admin ...)
  • Interactive /xmas slash panel backed by cogs.ui.panel_kit
"""
from __future__ import annotations

import logging
import random
import time
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from cogs.events import christmas_core as C
from cogs.ui import panel_kit as K
from utils.database import (
    get_announce_channel,
    get_spawn_channel,
    get_user,
    load_users,
    mutate_user,
)

log = logging.getLogger("beyblade_bot.christmas")

COLOR_WINTER = 0x4ECBFF
COLOR_GOLD = 0xF2C96B
COLOR_GIFT = 0xE65C6E
COLOR_BOSS = 0x2B72C8


# ── Shared Reward Delivery Helpers ────────────────────────────────────────────

def _grant_booster_pack_sync(profile: dict, user_id: int) -> str:
    """Roll 1 Booster Pack Bey and add to profile inventory if space permits."""
    try:
        from cogs.economy.shop import _load_booster_pool, _weighted_roll
        from utils.inventory import can_add

        pool = _load_booster_pool()
        if not pool:
            profile["coins"] = int(profile.get("coins", 0) or 0) + 12_000
            return "📦 Booster pool empty — refunded **+12,000** 🪙"
        if not can_add(profile):
            profile["coins"] = int(profile.get("coins", 0) or 0) + 12_000
            return "🎒 Inventory full — Booster Pack converted to **+12,000** 🪙"
        picks = _weighted_roll(pool, k=1)
        if not picks:
            profile["coins"] = int(profile.get("coins", 0) or 0) + 12_000
            return "📦 Booster roll failed — refunded **+12,000** 🪙"
        bey = picks[0]
        name = str(bey.get("name") or "Unknown Bey")
        rarity = str(bey.get("rarity") or "Common")
        profile.setdefault("inventory", []).append(name)
        if profile.get("active_beyblade") is None:
            profile["active_beyblade"] = name
        return f"🌀 **{name}** (*{rarity}*) from Booster Pack!"
    except Exception:
        log.exception("christmas booster pack grant failed for %s", user_id)
        profile["coins"] = int(profile.get("coins", 0) or 0) + 12_000
        return "📦 Booster Pack unavailable — granted **+12,000** 🪙"


def _grant_avatar_pack_sync(
    profile: dict,
    tier: str,
    *,
    channel_id: int | None = None,
    tag: str = "xmas",
    seq: int = 0,
) -> tuple[str, dict | None]:
    """Roll 1 Avatar from the requested pack tier and enqueue in ;avatarrewards."""
    try:
        from uuid import uuid4

        from cogs.avatar import avatar_engine
        from cogs.avatar.avatar_engine import avatar_is_available
        from cogs.avatar.avatar_rewards import enqueue
        from cogs.avatar.avatar_shop import PACK_GUARANTEE, PACK_POOL, _pull_from_pool

        t = tier.lower()
        all_avatars = avatar_engine.get_all_avatars()
        by_rarity: dict[str, list[dict]] = {}
        for av in all_avatars:
            if not avatar_is_available(av):
                continue
            by_rarity.setdefault(str(av.get("rarity") or "Common"), []).append(av)
        pool = list(PACK_POOL.get(t, ("Common", "Rare")))
        guarantee = PACK_GUARANTEE.get(t)
        av = _pull_from_pool(t, pool, by_rarity, exact_rarity=guarantee)
        if not av:
            av = _pull_from_pool(t, list(by_rarity.keys()), by_rarity)
        if not av:
            profile["coins"] = int(profile.get("coins", 0) or 0) + 6_000
            return f"🖼️ {t.title()} Avatar Pack unavailable — granted **+6,000** 🪙", None
        reward = enqueue(
            profile,
            av["id"],
            reward_id=f"{tag}:{time.time_ns()}:{seq}:{uuid4().hex[:6]}",
            channel_id=channel_id,
        )
        return f"🖼️ **{av.get('name', av['id'])}** (*{av.get('rarity', t.title())}*) queued in `;avatarrewards`", reward
    except Exception:
        log.exception("christmas avatar pack grant failed")
        profile["coins"] = int(profile.get("coins", 0) or 0) + 6_000
        return f"🖼️ {tier.title()} Avatar Pack fallback — granted **+6,000** 🪙", None


async def _present_avatar_rewards(
    bot: commands.Bot,
    user_id: int,
    rewards: list[dict],
    channel=None,
) -> None:
    """Best-effort immediate Keep/Sell prompt for already-persisted avatar rewards."""
    if not rewards:
        return
    try:
        from cogs.avatar.avatar_rewards import present
    except Exception:
        log.exception("failed to import avatar_rewards.present")
        return
    for reward in rewards:
        try:
            await present(bot, user_id, reward, channel)
        except Exception:
            log.warning(
                "Could not immediately present avatar reward %s for %s; recoverable via ;avatarrewards",
                reward.get("id"),
                user_id,
                exc_info=True,
            )


async def _player_attack_stat(user_id: int) -> tuple[int, str] | None:
    """Resolve player's equipped blade ATK stat (including parts & boss copies)."""
    profile = await get_user(user_id)
    active = profile.get("active_beyblade")
    if not active:
        return None
    try:
        from cogs.battle.boss import boss_copy as _bcopy
        blade, _copy = await _bcopy.equipped_blade(user_id)
    except Exception:
        from utils.database import get_beyblade
        blade = get_beyblade(active)
    if not blade:
        return None
    atk = int((blade.get("stats") or {}).get("attack", 50))
    try:
        from cogs.economy.shop import get_part_stat_deltas
        pd = get_part_stat_deltas(profile.get("equipped_parts", []))
        atk += int(pd.get("attack", 0))
    except Exception:
        pass
    return max(10, atk), str(blade.get("name") or active)


def _phase_banner(phase: str) -> str:
    target = C.phase_target_ts(phase)
    if phase == "before":
        return f"⏳ Starts <t:{target}:R> (<t:{target}:f>)"
    if phase == "active":
        return f"🎄 **LIVE NOW** — Earning ends <t:{target}:R>"
    if phase == "grace":
        return f"🛒 **Shop Grace Period** — Shop closes <t:{target}:R>"
    return "❄️ **Winter Stadium 2026 has ended.** Unlocked themes remain yours forever!"


# ── Interactive Views ─────────────────────────────────────────────────────────

class FallingPresentView(discord.ui.View):
    """First-to-grab Falling Present drop for spawn channels."""

    def __init__(self, *, guild_id: int, override_phase: str | None = None):
        super().__init__(timeout=C.FALLING_PRESENT_TIMEOUT_S)
        self.guild_id = int(guild_id)
        self.override_phase = override_phase
        self.claimed_by: int | None = None
        self.message: discord.Message | None = None

    @discord.ui.button(label="Grab Present!", emoji="🎁", style=discord.ButtonStyle.success)
    async def grab(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if self.claimed_by is not None:
            return await interaction.response.send_message(
                "Too slow! Someone already grabbed this present. ❄️", ephemeral=True
            )
        if not C.is_earning_open(override=self.override_phase):
            button.disabled = True
            return await interaction.response.edit_message(view=self)

        # Synchronous lock before any await prevents double-claims from simultaneous clicks.
        self.claimed_by = interaction.user.id
        button.disabled = True
        button.label = f"Claimed by {interaction.user.display_name[:40]}"
        button.style = discord.ButtonStyle.secondary

        sf = random.randint(C.FALLING_PRESENT_SF_MIN, C.FALLING_PRESENT_SF_MAX)
        got_box = random.random() < C.FALLING_PRESENT_BOX_CHANCE

        def apply(prof: dict) -> int:
            granted = C.grant_snowflakes(prof, sf, capped=False)
            if got_box:
                C.grant_presents(prof, 1)
            return granted

        sf_granted = await mutate_user(interaction.user.id, apply)

        bonus_text = " + **1× 🎁 Mystery Present Box**" if got_box else ""
        cap_note = " *(daily 550 cap reached)*" if sf_granted < sf else ""
        embed = discord.Embed(
            title="🎁 Falling Present Claimed!",
            description=(
                f"**{interaction.user.mention}** caught the drop and won "
                f"**+{sf_granted} ❄️ Snowflakes**{bonus_text}!{cap_note}"
            ),
            color=COLOR_GOLD,
        )
        embed.set_footer(text="Winter Stadium 2026 • Counts toward the 550/day total cap")
        await interaction.response.edit_message(embed=embed, view=self)

    async def on_timeout(self) -> None:
        if self.claimed_by is not None or self.message is None:
            return
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True
                item.label = "Melted away…"
                item.style = discord.ButtonStyle.secondary
        try:
            embed = discord.Embed(
                title="❄️ Falling Present Melted",
                description="Nobody grabbed the present in time! Better luck on the next drop.",
                color=0x5B7083,
            )
            await self.message.edit(embed=embed, view=self)
        except Exception:
            pass


class ChristmasShopView(discord.ui.View):
    """Interactive select + Buy button view for the Festive Event Shop."""

    def __init__(self, cog: "ChristmasCog", user_id: int, timeout: float = 180):
        super().__init__(timeout=timeout)
        self.cog = cog
        self.user_id = int(user_id)
        self.selected_key: str = "profile_theme"

        options = [
            discord.SelectOption(
                label=f"{item['name']} ({item['cost']} ❄️)"[:100],
                value=key,
                description=item["description"][:100],
                emoji=item["emoji"],
                default=(key == self.selected_key),
            )
            for key, item in list(C.SHOP_ITEMS.items())[:25]
        ]
        sel = discord.ui.Select(
            placeholder="Choose a Winter Stadium reward…",
            min_values=1,
            max_values=1,
            options=options,
        )
        sel.callback = self._on_select
        self.add_item(sel)

    async def _on_select(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id:
            return await interaction.response.send_message(
                "Run `;xmas shop` to open your own shop menu.", ephemeral=True
            )
        self.selected_key = interaction.data["values"][0]  # type: ignore[index]
        for child in self.children:
            if isinstance(child, discord.ui.Select):
                for opt in child.options:
                    opt.default = (opt.value == self.selected_key)
        await interaction.response.edit_message(view=self)

    @discord.ui.button(label="Buy Selected", emoji="🛒", style=discord.ButtonStyle.success, row=1)
    async def buy_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            return await interaction.response.send_message(
                "Run `;xmas shop` to open your own shop menu.", ephemeral=True
            )
        embed, ok = await self.cog._perform_shop_purchase(
            interaction.user.id, self.selected_key, channel_id=interaction.channel_id
        )
        await interaction.response.send_message(embed=embed, ephemeral=(not ok))


# ── /xmas Slash Panel Spec ────────────────────────────────────────────────────

class XmasSpec(K.PrefixSpec):
    title = "🎄  Winter Stadium 2026"
    colour = COLOR_WINTER
    placeholder = "Choose a Christmas event action…"
    public = True

    ACTIONS = (
        K.PanelAction("hub", "Event Hub", "countdown, balance & daily cap", "🎄", invoke="xmas"),
        K.PanelAction("claim", "Advent Claim", "claim today's 5-day Advent reward", "📅", invoke="xmas claim"),
        K.PanelAction("open", "Open Presents", "open Mystery Present Boxes (1–10)", "🎁",
                      invoke="xmas open", needs=("amount",), binds={"count": "amount"}),
        K.PanelAction("shop", "Event Shop", "browse & buy exclusive rewards", "🛒", invoke="xmas shop"),
        K.PanelAction("boss", "Frost Dragoon", "check holiday raid boss status", "🐉", invoke="xmas boss"),
        K.PanelAction("attack", "Attack Boss", "hit Frost Dragoon (30s cooldown)", "⚔️", invoke="xmas boss attack"),
        K.PanelAction("gift", "Secret Santa", "gift present or snowflakes to a player", "🎅",
                      invoke="xmas gift", needs=("user", "text", "amount"),
                      binds={"member": "user", "kind": "text", "amount": "amount"}),
        K.PanelAction("equip", "Equip Theme", "winter profile / info / default", "🎨",
                      invoke="xmas equip", needs=("text",), binds={"which": "text"}),
        K.PanelAction("top", "Leaderboard", "top Snowflake collectors", "🏆", invoke="xmas top"),
    )


# ── The Cog ───────────────────────────────────────────────────────────────────

class ChristmasCog(commands.Cog, name="Christmas Event"):
    """Winter Stadium 2026 seasonal event."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    # ── Helpers ───────────────────────────────────────────────────────────────

    def _override(self) -> str | None:
        return C.load_event_state().get("override_phase")

    def _phase(self) -> str:
        return C.current_phase(override=self._override())

    def _track_activity(self, guild_id: int | None, user_ids: list[int], channel_id: int | None = None) -> None:
        if not guild_id:
            return
        state = C.load_event_state()
        gs = C.get_guild_state(state, guild_id)
        now = time.time()
        ap = gs["active_players"]
        for uid in user_ids:
            if uid:
                ap[str(int(uid))] = now
        if channel_id:
            gs["last_channel_id"] = int(channel_id)
        C.prune_active_players(gs, now=now)
        C.save_event_state(state)

    async def _perform_shop_purchase(
        self, user_id: int, item_key: str, *, channel_id: int | None = None
    ) -> tuple[discord.Embed, bool]:
        override = self._override()
        def txn(profile: dict):
            extra_lines: list[str] = []
            pending_rewards: list[dict] = []
            res = C.buy_shop_item(profile, item_key, override=override)
            item = res["item"]
            kind = item["kind"]
            if kind == "booster_pack":
                extra_lines.append(_grant_booster_pack_sync(profile, user_id))
            elif kind == "avatar_pack":
                note, reward = _grant_avatar_pack_sync(
                    profile, str(item["value"]), channel_id=channel_id, tag="xmas_shop"
                )
                extra_lines.append(note)
                if reward:
                    pending_rewards.append(reward)
            elif kind == "profile_theme":
                extra_lines.append("✨ Equipped automatically! Run `;profile` to see it.")
            elif kind == "info_theme":
                extra_lines.append("✨ Equipped automatically! Run `;info <bey>` to see it.")
            elif kind == "present":
                extra_lines.append("🎁 Open it anytime with `;xmas open`.")
            elif kind == "surge_minutes":
                extra_lines.append(f"⚡ 10× EXP Surge extended by **+{item['value']}m**!")
            elif kind == "coins":
                extra_lines.append(f"🪙 **+{int(item['value']):,}** Beycoins added!")
            res["extra_lines"] = extra_lines
            res["pending_rewards"] = pending_rewards
            return res

        try:
            res = await mutate_user(user_id, txn)
        except C.EventError as exc:
            return (
                discord.Embed(title="❌ Purchase Refused", description=str(exc), color=0xE74C3C),
                False,
            )

        pending_rewards = res.get("pending_rewards") or []
        if pending_rewards:
            channel = self.bot.get_channel(int(channel_id)) if channel_id else None
            await _present_avatar_rewards(self.bot, user_id, pending_rewards, channel)

        extra_lines = res.get("extra_lines") or []
        item = res["item"]
        desc = (
            f"Purchased **{item['emoji']} {item['name']}** for **{res['spent']:,} ❄️**!\n"
            f"Remaining Balance: **{res['remaining_snowflakes']:,} ❄️**"
        )
        if extra_lines:
            desc += "\n\n" + "\n".join(extra_lines)
        embed = discord.Embed(title="🛒 Purchase Complete!", description=desc, color=COLOR_GOLD)
        embed.set_footer(text="Winter Stadium 2026 • Event Shop")
        return embed, True

    async def _post_falling_present(self, channel: discord.abc.Messageable, guild_id: int) -> discord.Message:
        embed = discord.Embed(
            title="🎁 A Falling Present Appeared!",
            description=(
                "A gift tumbled out of Santa's sleigh!\n"
                f"First blader to click **Grab Present!** wins **{C.FALLING_PRESENT_SF_MIN}–{C.FALLING_PRESENT_SF_MAX} ❄️**"
                " *(+ chance for a 🎁 Mystery Present Box)*!\n\n"
                f"Expires <t:{int(time.time()) + C.FALLING_PRESENT_TIMEOUT_S}:R>."
            ),
            color=COLOR_GIFT,
        )
        embed.set_footer(text="Winter Stadium 2026 • Falling Present Drop")
        view = FallingPresentView(guild_id=guild_id, override_phase=self._override())
        msg = await channel.send(embed=embed, view=view)
        view.message = msg
        return msg

    async def _spawn_boss_in_channel(
        self, channel: discord.abc.Messageable, guild_id: int, *, hp_override: int | None = None
    ) -> dict:
        state = C.load_event_state()
        gs = C.get_guild_state(state, guild_id)
        active_count = C.prune_active_players(gs)
        boss = C.create_boss_doc(
            getattr(channel, "id", 0),
            max(1, active_count),
            hp_override=hp_override,
        )
        gs["boss"] = boss
        gs["last_boss_spawn_ts"] = time.time()
        gs["last_channel_id"] = getattr(channel, "id", None)
        C.save_event_state(state)

        embed = discord.Embed(
            title=f"🐉 Holiday Raid Boss: {boss['name']}!",
            description=(
                f"A wild **{boss['name']}** has stormed the Winter Stadium!\n\n"
                f"{C.hp_bar(boss['hp'], boss['max_hp'])}\n"
                f"**HP:** `{boss['hp']:,} / {boss['max_hp']:,}` *(scaled for {boss['active_scale_players']} active blader(s))*\n"
                f"**Cooldown:** {C.BOSS_COOLDOWN_S}s per player\n"
                f"**Leaves:** <t:{int(boss['expires_at'])}:R>\n\n"
                "Team up with **`;xmas boss attack`** for Snowflakes, Coins, and Top-3 Present Boxes!"
            ),
            color=COLOR_BOSS,
        )
        embed.set_footer(text="Winter Stadium 2026 • Co-op Holiday Raid")
        await channel.send(embed=embed)
        return boss

    # ── Event Listeners (Zero edits to battle/spawn core) ─────────────────────

    @commands.Cog.listener()
    async def on_beycord_battle_end(self, winner_id, participant_ids, guild_id) -> None:
        if not C.is_earning_open(override=self._override()):
            return
        try:
            pids = [int(p) for p in (participant_ids or []) if p]
            self._track_activity(guild_id, pids)
            win_id = int(winner_id) if winner_id else None
            for pid in pids:
                amt = C.REWARD_BATTLE_PLAY + (C.REWARD_BATTLE_WIN_BONUS if pid == win_id else 0)
                await mutate_user(pid, lambda p, a=amt: C.grant_snowflakes(p, a, capped=True))
        except Exception:
            log.debug("christmas battle listener error", exc_info=True)

    @commands.Cog.listener()
    async def on_beycord_spawn_catch(self, user_id: int) -> None:
        if not C.is_earning_open(override=self._override()):
            return
        try:
            got_box = random.random() < C.SPAWN_CATCH_PRESENT_CHANCE

            def apply(prof: dict) -> None:
                C.grant_spawn_snowflakes(prof, C.REWARD_SPAWN_CATCH)
                if got_box:
                    C.grant_presents(prof, 1)

            await mutate_user(int(user_id), apply)
        except Exception:
            log.debug("christmas spawn catch listener error", exc_info=True)

    @commands.Cog.listener()
    async def on_beycord_stamina_move(self, user_id: int) -> None:
        if not C.is_earning_open(override=self._override()):
            return
        try:
            await mutate_user(int(user_id), lambda p: C.grant_snowflakes(p, C.REWARD_STAMINA_MOVE, capped=True))
        except Exception:
            log.debug("christmas stamina listener error", exc_info=True)

    async def _post_tala_boss_challenge(self, channel) -> None:
        try:
            from cogs.battle.boss import tala as _tala

            class _TalaChallengeView(discord.ui.View):
                def __init__(self, bot: commands.Bot):
                    super().__init__(timeout=300)
                    self.bot = bot

                @discord.ui.button(
                    label="Challenge Tala (1v1 · IQ 6)",
                    emoji="❄️",
                    style=discord.ButtonStyle.blurple,
                )
                async def btn_challenge(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
                    boss_cog = (
                        self.bot.get_cog("Boss")
                        or self.bot.get_cog("Bosses")
                        or self.bot.get_cog("BossBattle")
                    )
                    if boss_cog is None or not hasattr(boss_cog, "launch"):
                        return await interaction.response.send_message(
                            "⚠️ Boss battle system is unavailable right now.", ephemeral=True
                        )
                    await boss_cog.launch(interaction, "tala")

            embed = discord.Embed(
                title="❄️ TALA (WOLBORG) HAS APPEARED!",
                description=(
                    f"After **{C.TALA_BOSS_SPAWN_EVERY} Bey spawns**, **Tala** enters the Winter Stadium!\n\n"
                    "• **Mode:** 1v1 Solo Only\n"
                    "• **Difficulty:** IQ 6 · Grandmaster\n"
                    "• **Rewards:** 🎁 **1× Winter Box**, 🎟️ **1× Winter Coupon**, "
                    "🏅 **Winter Champion** title!"
                ),
                color=COLOR_WINTER,
            )
            embed.set_image(url=_tala.TALA_IMAGE_URL)
            await channel.send(embed=embed, view=_TalaChallengeView(self.bot))
        except Exception:
            log.exception("Failed to post Tala %d-spawn challenge", C.TALA_BOSS_SPAWN_EVERY)

    @commands.Cog.listener()
    async def on_beycord_spawn_cycle(self, channel) -> None:
        if not C.is_earning_open(override=self._override()):
            return
        guild = getattr(channel, "guild", None)
        if guild is None:
            return
        try:
            now = time.time()
            state = C.load_event_state()
            gs = C.get_guild_state(state, guild.id)
            gs["last_channel_id"] = int(channel.id)

            _spawn_count, spawn_tala = C.register_guild_spawn(gs)
            do_drop = (
                (now - float(gs.get("last_drop_ts") or 0)) >= C.FALLING_PRESENT_COOLDOWN_S
                and random.random() < C.FALLING_PRESENT_CHANCE
            )
            boss_live = C.is_boss_live(gs.get("boss"), now=now)
            do_boss = (
                not boss_live
                and (now - float(gs.get("last_boss_spawn_ts") or 0)) >= C.BOSS_AUTO_SPAWN_COOLDOWN_S
            )

            if do_drop:
                gs["last_drop_ts"] = now
            C.save_event_state(state)

            if spawn_tala:
                await self._post_tala_boss_challenge(channel)
            if do_drop:
                await self._post_falling_present(channel, guild.id)
            if do_boss:
                target_ch = channel
                spawn_id = get_spawn_channel(guild.id)
                if spawn_id and spawn_id != channel.id:
                    found = guild.get_channel(spawn_id)
                    if found is not None:
                        target_ch = found
                await self._spawn_boss_in_channel(target_ch, guild.id)
        except Exception:
            log.debug("christmas spawn cycle listener error", exc_info=True)

    # ── Slash Entry Point (/xmas) ─────────────────────────────────────────────

    @app_commands.command(name="xmas", description="Winter Stadium 2026 Christmas Event hub")
    async def slash_xmas(self, interaction: discord.Interaction) -> None:
        view = K.PanelView(XmasSpec(), self.bot, interaction.user, interaction.guild, interaction.channel)
        await interaction.response.send_message(embed=view.embed(), view=view, ephemeral=True)
        try:
            view.message = await interaction.original_response()
        except Exception:
            pass

    # ── Prefix Group (;xmas) ──────────────────────────────────────────────────

    @commands.group(name="xmas", aliases=["christmas", "winter"], invoke_without_command=True)
    async def xmas(self, ctx: commands.Context) -> None:
        """Winter Stadium 2026 Christmas Event Hub."""
        profile = await get_user(ctx.author.id)
        ev = C.ensure_event_profile(profile)
        phase = self._phase()
        state = C.load_event_state()
        boss_line = "None active right now."
        if ctx.guild:
            gs = C.get_guild_state(state, ctx.guild.id)
            boss = gs.get("boss")
            if C.is_boss_live(boss):
                boss_line = (
                    f"**{boss['name']}** — `{boss['hp']:,} / {boss['max_hp']:,} HP` "
                    f"(leaves <t:{int(boss['expires_at'])}:R>)"
                )

        cap_bar = C.progress_bar(ev["daily_total_earned"], C.DAILY_TOTAL_CAP, length=10)
        embed = discord.Embed(
            title="🎄 Winter Stadium 2026",
            description=_phase_banner(phase),
            color=COLOR_WINTER,
        )
        embed.add_field(
            name="Your Holiday Wallet",
            value=(
                f"❄️ **Snowflakes:** `{ev['snowflakes']:,}`\n"
                f"🎁 **Present Boxes:** `{ev['presents']}`\n"
                f"📅 **Advent Progress:** `{ev['advent_day']} / 5` days\n"
                f"🎅 **Gifts Sent Today:** `{ev['gifts_sent_count']} / {C.GIFT_DAILY_LIMIT}`"
            ),
            inline=True,
        )
        embed.add_field(
            name="Daily Cap (IST)",
            value=(
                f"{cap_bar}\n"
                f"`{ev['daily_total_earned']} / {C.DAILY_TOTAL_CAP} ❄️` total\n"
                f"*Grind `{ev['daily_earned']}/{C.DAILY_GRIND_CAP}` · Spawn `{ev['daily_spawn_earned']}/{C.DAILY_SPAWN_CAP}`*"
            ),
            inline=True,
        )
        embed.add_field(name="🐉 Holiday Raid Boss", value=boss_line, inline=False)
        embed.add_field(
            name="Quick Commands",
            value=(
                "`;xmas claim` — Claim daily Advent reward\n"
                "`;xmas open [1-10]` — Open Mystery Present Box(es)\n"
                "`;xmas shop` / `;xmas buy <item>` — Exclusive event shop\n"
                "`;xmas boss` / `;xmas boss attack` — Fight Frost Dragoon\n"
                "`;xmas gift @user <present|snowflakes> <amt>` — Secret Santa\n"
                "`;xmas equip <profile|info|default>` — Equip festive theme\n"
                "`;xmas top` — Snowflake leaderboard"
            ),
            inline=False,
        )
        embed.set_footer(text="Dec 24–28, 2026 (IST) • Shop grace period until Dec 30, 23:59 IST")
        await ctx.send(embed=embed)

    @xmas.command(name="claim", aliases=["advent", "daily"])
    async def xmas_claim(self, ctx: commands.Context) -> None:
        """Claim your daily 5-day Advent Calendar reward."""
        override = self._override()

        def txn(profile: dict):
            pack_note = ""
            pending_rewards: list[dict] = []
            res = C.claim_advent(profile, override=override)
            if res.get("avatar_pack"):
                pack_note, reward = _grant_avatar_pack_sync(
                    profile, str(res["avatar_pack"]), channel_id=ctx.channel.id, tag="xmas_advent"
                )
                if reward:
                    pending_rewards.append(reward)
            res["pack_note"] = pack_note
            res["pending_rewards"] = pending_rewards
            return res

        try:
            res = await mutate_user(ctx.author.id, txn)
        except C.EventError as exc:
            return await ctx.send(f"❄️ {exc}")

        await _present_avatar_rewards(self.bot, ctx.author.id, res.get("pending_rewards") or [], ctx.channel)

        pack_note = res.get("pack_note") or ""
        lines = [
            f"❄️ **+{res['base_snowflakes']:,}** Snowflakes",
            f"🎁 **+{res['presents']}** Mystery Present Box(es)",
        ]
        if res["coins"]:
            lines.append(f"🪙 **+{res['coins']:,}** Beycoins")
        if res["surge_minutes"]:
            lines.append(f"⚡ **+{res['surge_minutes']}m** EXP Surge")
        if pack_note:
            lines.append(pack_note)
        if res.get("info_theme"):
            lines.append("🌀 **UNLOCKED & EQUIPPED: Winter Stadium `;info` Card!** (Exclusive, kept forever)")
        elif res.get("already_owned_theme"):
            lines.append(f"🌀 Theme already owned → bonus **+{res['dup_theme_snowflakes']} ❄️**!")

        track = " ".join(
            f"**[D{i}]**" if i <= res["day"] else f"D{i}"
            for i in range(1, len(C.ADVENT_DAYS) + 1)
        )
        embed = discord.Embed(
            title=f"📅 Advent {res['label']}",
            description=f"{track}\n\n" + "\n".join(lines),
            color=COLOR_GOLD,
        )
        embed.set_footer(text="Resets daily at 00:00 IST • Winter Stadium 2026")
        await ctx.send(embed=embed)

    @xmas.command(name="open", aliases=["unbox"])
    async def xmas_open(self, ctx: commands.Context, count: int = 1) -> None:
        """Open 1–10 Winter Boxes."""

        def txn(profile: dict):
            pack_notes: list[str] = []
            pending_rewards: list[dict] = []
            res = C.open_presents(profile, count)
            for idx, tier in enumerate(res["avatar_packs"]):
                note, reward = _grant_avatar_pack_sync(
                    profile, tier, channel_id=ctx.channel.id, tag="xmas_box", seq=idx
                )
                pack_notes.append(note)
                if reward:
                    pending_rewards.append(reward)
            for _ in range(res["booster_packs"]):
                pack_notes.append(_grant_booster_pack_sync(profile, ctx.author.id))
            res["pack_notes"] = pack_notes
            res["pending_rewards"] = pending_rewards
            return res

        try:
            res = await mutate_user(ctx.author.id, txn)
        except C.EventError as exc:
            return await ctx.send(f"🎁 {exc}")

        await _present_avatar_rewards(self.bot, ctx.author.id, res.get("pending_rewards") or [], ctx.channel)

        pack_notes = res.get("pack_notes") or []
        body = "\n".join(res["lines"])
        if pack_notes:
            body += "\n\n**Pack Pulls:**\n" + "\n".join(pack_notes)
        has_rare = bool(res.get("tala_pulls") or res.get("winter_bey_pulls"))
        embed = discord.Embed(
            title=f"🎁 Opened {res['opened']} Winter Box(es)!",
            description=body,
            color=COLOR_GOLD if has_rare else COLOR_GIFT,
        )
        embed.set_footer(
            text=f"Remaining Winter Boxes: {res['remaining_presents']} · Tala Set Pity: {res['pity']}/{res['pity_max']}"
        )
        await ctx.send(embed=embed)

    @xmas.command(name="rates", aliases=["rating", "odds"])
    async def xmas_rates(self, ctx: commands.Context) -> None:
        """Show Winter Box drop rates and your current Tala Set pity counter."""
        profile = await get_user(ctx.author.id)
        ev = C.ensure_event_profile(profile)
        embed = discord.Embed(
            title="🎁 Winter Box Drop Rates (Box Rating)",
            description=C.winter_box_rates_text(pity=ev["winter_box_pity"]),
            color=COLOR_WINTER,
        )
        embed.set_footer(text=f"Winter Boxes: {ev['presents']} · Winter Coupons: {ev['winter_coupons']} · Exchange: 80 ❄️ = 1 Box")
        await ctx.send(embed=embed)

    @xmas.command(name="coupon", aliases=["redeemcoupon", "coupons"])
    async def xmas_coupon(self, ctx: commands.Context) -> None:
        """Redeem 1x Winter Coupon for a guaranteed unowned Winter exclusive."""
        try:
            res = await mutate_user(ctx.author.id, C.redeem_winter_coupon)
        except C.EventError as exc:
            return await ctx.send(f"🎟️ {exc}")
        embed = discord.Embed(
            title="🎟️ Winter Coupon Redeemed!",
            description=res["message"],
            color=COLOR_GOLD,
        )
        embed.set_footer(text=f"Remaining Winter Coupons: {res['remaining_coupons']}")
        await ctx.send(embed=embed)

    @xmas.command(name="shop", aliases=["store"])
    async def xmas_shop(self, ctx: commands.Context) -> None:
        """Browse the exclusive Winter Stadium 2026 Event Shop."""
        profile = await get_user(ctx.author.id)
        ev = C.ensure_event_profile(profile)
        from utils.profile_cosmetics import owned_themes
        from utils.info_card_cosmetics import owned_info_themes

        p_owned = owned_themes(profile)
        i_owned = owned_info_themes(profile)
        daily_counts = ev["shop_daily"]["counts"]

        embed = discord.Embed(
            title="🛒 Winter Stadium 2026 Shop",
            description=(
                f"{_phase_banner(self._phase())}\n"
                f"Your Balance: **{ev['snowflakes']:,} ❄️** · **{ev['presents']} 🎁**\n"
                "Select an item below or type `;xmas buy <item_key>`."
            ),
            color=COLOR_WINTER,
        )
        for key, item in C.SHOP_ITEMS.items():
            tag = ""
            if item["kind"] == "profile_theme" and item["value"] in p_owned:
                tag = " · ✅ OWNED"
            elif item["kind"] == "info_theme" and item["value"] in i_owned:
                tag = " · ✅ OWNED"
            elif item.get("daily_limit") is not None:
                used = int(daily_counts.get(key) or 0)
                tag = f" · ({used}/{item['daily_limit']} today)"
            embed.add_field(
                name=f"{item['emoji']} {item['name']} — {item['cost']:,} ❄️{tag}",
                value=f"`{key}` — {item['description']}",
                inline=False,
            )
        embed.set_footer(text="Event cosmetics are exclusive to Christmas 2026 and kept forever.")
        await ctx.send(embed=embed, view=ChristmasShopView(self, ctx.author.id))

    @xmas.command(name="buy")
    async def xmas_buy(self, ctx: commands.Context, *, item: str) -> None:
        """Buy an item from the Winter Stadium Event Shop."""
        embed, _ok = await self._perform_shop_purchase(ctx.author.id, item, channel_id=ctx.channel.id)
        await ctx.send(embed=embed)

    @xmas.command(name="equip")
    async def xmas_equip(self, ctx: commands.Context, which: str = "profile") -> None:
        """Equip your unlocked Winter Stadium theme (profile | info | default)."""
        target = which.strip().lower()
        from utils.profile_cosmetics import ProfileCosmeticError, apply_profile_equip
        from utils.info_card_cosmetics import InfoCardCosmeticError, apply_info_card_equip

        def txn(profile: dict) -> str:
            if target in ("profile", "winter", "winter_stadium"):
                res = apply_profile_equip(profile, C.EVENT_THEME_PROFILE)
                return f"🪪 Equipped **{res['name']}** profile theme! Try `;profile`."
            if target in ("info", "info_card", "winter_info", "winter_stadium_info"):
                res = apply_info_card_equip(profile, C.EVENT_THEME_INFO)
                return f"🌀 Equipped **{res['name']}**! Try `;info <bey>`."
            if target in ("default", "reset", "normal"):
                apply_profile_equip(profile, "default")
                apply_info_card_equip(profile, "default")
                return "🔄 Reset both Profile Card and `;info` Card to **Default**."
            raise C.EventError("Usage: `;xmas equip <profile|info|default>`")

        try:
            msg = await mutate_user(ctx.author.id, txn)
            await ctx.send(msg)
        except (ProfileCosmeticError, InfoCardCosmeticError, C.EventError) as exc:
            await ctx.send(f"🎨 {exc}")

    @xmas.command(name="gift", aliases=["santa"])
    async def xmas_gift(self, ctx: commands.Context, member: discord.Member, kind: str, amount: int = 1) -> None:
        """Secret Santa: gift Mystery Present Box(es) or Snowflakes to a friend."""
        if member.bot:
            return await ctx.send("🤖 Bots don't have stockings to stuff!")
        created_ts = None
        if getattr(ctx.author, "created_at", None) is not None:
            created_ts = ctx.author.created_at.timestamp()

        override = self._override()

        def sender_txn(profile: dict):
            norm, amt = C.validate_gift(
                profile,
                ctx.author.id,
                member.id,
                kind,
                amount,
                sender_created_at_ts=created_ts,
                override=override,
            )
            ev = C.ensure_event_profile(profile)
            if norm == "present":
                ev["presents"] -= amt
            else:
                ev["snowflakes"] -= amt
            ev["gifts_sent_count"] += 1
            return norm, amt, ev["gifts_sent_count"]

        try:
            norm, amt, sent_today = await mutate_user(ctx.author.id, sender_txn)
        except C.EventError as exc:
            return await ctx.send(f"🎅 {exc}")

        def recv_txn(profile: dict) -> None:
            if norm == "present":
                C.grant_presents(profile, amt)
            else:
                C.grant_snowflakes(profile, amt, capped=False, respect_total_cap=False)

        await mutate_user(member.id, recv_txn)

        label = f"**{amt}× 🎁 Mystery Present Box(es)**" if norm == "present" else f"**{amt:,} ❄️ Snowflakes**"
        embed = discord.Embed(
            title="🎅 Secret Santa Delivery!",
            description=f"**{ctx.author.mention}** gifted {label} to **{member.mention}**!",
            color=COLOR_GIFT,
        )
        embed.set_footer(text=f"Gifts sent today: {sent_today}/{C.GIFT_DAILY_LIMIT} • Bypasses recipient cap")
        await ctx.send(embed=embed)

    @xmas.group(name="boss", aliases=["raid"], invoke_without_command=True)
    @commands.guild_only()
    async def xmas_boss(self, ctx: commands.Context) -> None:
        """Check the active Frost Dragoon Holiday Raid Boss."""
        state = C.load_event_state()
        gs = C.get_guild_state(state, ctx.guild.id)
        boss = gs.get("boss")
        if not C.is_boss_live(boss):
            last_sp = float(gs.get("last_boss_spawn_ts") or 0)
            nxt = int(last_sp + C.BOSS_AUTO_SPAWN_COOLDOWN_S) if last_sp else 0
            hint = f" Next auto-spawn possible <t:{nxt}:R>." if nxt > time.time() else ""
            return await ctx.send(f"🐉 No active **Frost Dragoon** raid right now.{hint}")

        dmg_map = boss.get("damage") or {}
        top = sorted(dmg_map.items(), key=lambda kv: kv[1], reverse=True)[:5]
        lb = "\n".join(
            f"`#{i}` <@{uid}> — **{dmg:,}** dmg"
            for i, (uid, dmg) in enumerate(top, 1)
        ) or "No attacks yet — strike first!"

        embed = discord.Embed(
            title=f"🐉 {boss['name']} — Raid Status",
            description=(
                f"{C.hp_bar(boss['hp'], boss['max_hp'])}\n"
                f"**HP:** `{boss['hp']:,} / {boss['max_hp']:,}`\n"
                f"**Leaves:** <t:{int(boss['expires_at'])}:R>\n"
                f"**Attack:** `;xmas boss attack` ({C.BOSS_COOLDOWN_S}s cooldown)"
            ),
            color=COLOR_BOSS,
        )
        embed.add_field(name="Top Damage Dealers", value=lb, inline=False)
        await ctx.send(embed=embed)

    @xmas_boss.command(name="attack", aliases=["hit", "fight"])
    @commands.guild_only()
    async def xmas_boss_attack(self, ctx: commands.Context) -> None:
        """Attack Frost Dragoon with your equipped Beyblade (30s cooldown)."""
        stat_info = await _player_attack_stat(ctx.author.id)
        if not stat_info:
            return await ctx.send("Equip a Beyblade first with `;equip <name>`!")
        atk, blade_name = stat_info

        state = C.load_event_state()
        gs = C.get_guild_state(state, ctx.guild.id)
        boss = gs.get("boss")
        try:
            hit = C.apply_boss_hit(boss, ctx.author.id, atk)
        except C.EventError as exc:
            return await ctx.send(f"❄️ {exc}")

        gs["active_players"][str(ctx.author.id)] = time.time()
        payouts = C.compute_boss_payouts(boss) if hit["killed"] else []
        if hit["killed"]:
            gs["boss"] = None
        C.save_event_state(state)

        crit_txt = " **💥 CRITICAL!**" if hit["crit"] else ""
        if not hit["killed"]:
            embed = discord.Embed(
                title=f"⚔️ {blade_name} struck {C.BOSS_NAME}!",
                description=(
                    f"Dealt **{hit['dealt']:,}** damage!{crit_txt}\n"
                    f"Your Total: **{hit['total_damage']:,}** dmg\n\n"
                    f"{C.hp_bar(hit['hp'], hit['max_hp'])}\n"
                    f"**HP:** `{hit['hp']:,} / {hit['max_hp']:,}`"
                ),
                color=COLOR_BOSS,
            )
            embed.set_footer(text=f"Next hit ready in {C.BOSS_COOLDOWN_S}s")
            return await ctx.send(embed=embed)

        # Distribute rewards on kill (bypasses daily cap)
        for p in payouts:
            def apply(prof: dict, po=p) -> None:
                C.grant_snowflakes(prof, po["snowflakes"], capped=False)
                prof["coins"] = int(prof.get("coins", 0) or 0) + int(po["coins"])
                if po["presents"]:
                    C.grant_presents(prof, po["presents"])

            await mutate_user(p["user_id"], apply)

        lines = []
        for p in payouts[:10]:
            box_txt = f" + {p['presents']}🎁" if p["presents"] else ""
            kill_txt = " *(killing blow)*" if p["killer"] else ""
            lines.append(
                f"`#{p['rank']}` <@{p['user_id']}> — **{p['damage']:,}** dmg → "
                f"+**{p['snowflakes']:,}** ❄️, +**{p['coins']:,}** 🪙{box_txt}{kill_txt}"
            )
        embed = discord.Embed(
            title=f"🎉 {C.BOSS_NAME} Defeated!",
            description=(
                f"**{ctx.author.mention}** landed the killing blow (**{hit['dealt']:,}** dmg{crit_txt})!\n\n"
                + ("\n".join(lines) or "No payouts.")
            ),
            color=COLOR_GOLD,
        )
        embed.set_footer(text="Raid rewards bypass the 350 grind sub-cap (counts toward 550/day total cap).")
        await ctx.send(embed=embed)

    @xmas_boss.command(name="spawn")
    @commands.guild_only()
    @commands.has_permissions(administrator=True)
    async def xmas_boss_spawn(self, ctx: commands.Context, hp: Optional[int] = None) -> None:
        """(Admin) Spawn Frost Dragoon in this channel."""
        await self._spawn_boss_in_channel(ctx.channel, ctx.guild.id, hp_override=hp)

    @xmas.command(name="top", aliases=["lb", "leaderboard"])
    async def xmas_top(self, ctx: commands.Context) -> None:
        """Show the top Winter Stadium 2026 Snowflake collectors."""
        users = load_users()
        ranked = []
        for uid, prof in (users or {}).items():
            if not isinstance(prof, dict):
                continue
            ev = prof.get(C.EVENT_ID)
            if not isinstance(ev, dict):
                continue
            total = int(ev.get("total_earned") or 0)
            if total > 0:
                ranked.append((uid, total, int(ev.get("snowflakes") or 0)))
        ranked.sort(key=lambda t: t[1], reverse=True)
        if not ranked:
            return await ctx.send("❄️ No Snowflakes earned yet! Play a battle or run `;xmas claim`.")

        lines = [
            f"`#{i}` <@{uid}> — **{total:,} ❄️** total *(bal: {bal:,})*"
            for i, (uid, total, bal) in enumerate(ranked[:10], 1)
        ]
        embed = discord.Embed(
            title="🏆 Winter Stadium 2026 Leaderboard",
            description="\n".join(lines),
            color=COLOR_GOLD,
        )
        await ctx.send(embed=embed)

    # ── Admin Controls ────────────────────────────────────────────────────────

    @xmas.group(name="admin", invoke_without_command=True)
    @commands.has_permissions(administrator=True)
    async def xmas_admin(self, ctx: commands.Context) -> None:
        """(Admin) Event status and controls."""
        await ctx.send(
            f"**Phase:** `{self._phase()}` (override: `{self._override()}`)\n"
            f"Subcommands: `;xmas admin drop` · `;xmas admin spawn [hp]` · `;xmas admin announce` · "
            f"`;xmas admin override <before|active|grace|ended|auto>`\n"
            f"Suggested gift code: `{C.XMAS2026_CODE_COMMAND}`"
        )

    @xmas_admin.command(name="drop")
    @commands.guild_only()
    @commands.has_permissions(administrator=True)
    async def xmas_admin_drop(self, ctx: commands.Context) -> None:
        """(Admin) Drop a Falling Present right now in this channel."""
        await self._post_falling_present(ctx.channel, ctx.guild.id)

    @xmas_admin.command(name="spawn")
    @commands.guild_only()
    @commands.has_permissions(administrator=True)
    async def xmas_admin_spawn(self, ctx: commands.Context, hp: Optional[int] = None) -> None:
        """(Admin) Spawn Frost Dragoon right now in this channel."""
        await self._spawn_boss_in_channel(ctx.channel, ctx.guild.id, hp_override=hp)

    @xmas_admin.command(name="announce")
    @commands.guild_only()
    @commands.has_permissions(administrator=True)
    async def xmas_admin_announce(self, ctx: commands.Context, channel: Optional[discord.TextChannel] = None) -> None:
        """(Admin) Post the Winter Stadium 2026 announcement embed."""
        target = channel
        if target is None:
            aid = get_announce_channel(ctx.guild.id)
            target = ctx.guild.get_channel(aid) if aid else ctx.channel
        preset = C.XMAS2026_ANNOUNCEMENT
        embed = discord.Embed(
            title=preset["title"],
            description=preset["description"],
            color=COLOR_GIFT,
        )
        embed.set_footer(text="Dec 24–28, 2026 (IST) • Shop grace period until Dec 30, 23:59 IST")
        await target.send(embed=embed)
        if target.id != ctx.channel.id:
            await ctx.send(f"📣 Announced Winter Stadium 2026 in {target.mention}.")

    @xmas_admin.command(name="override")
    @commands.has_permissions(administrator=True)
    async def xmas_admin_override(self, ctx: commands.Context, phase: str) -> None:
        """(Admin) Override event phase: before | active | grace | ended | auto."""
        p = phase.strip().lower()
        if p not in ("before", "active", "grace", "ended", "auto"):
            return await ctx.send("Choose one of: `before`, `active`, `grace`, `ended`, `auto`.")
        state = C.load_event_state()
        state["override_phase"] = None if p == "auto" else p
        C.save_event_state(state)
        await ctx.send(f"🎄 Event phase override set to **`{p}`** (effective phase: **`{self._phase()}`**).")


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ChristmasCog(bot))
