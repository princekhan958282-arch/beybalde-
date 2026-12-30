"""Owner-only Corruption progression and explicit resource confirmations."""
from __future__ import annotations

import logging

import discord

from utils import corruption_progress as P
from utils.database import get_user, mutate_user

log = logging.getLogger(__name__)


def equipped_corruption(profile):
    """Return only the record attached to the currently equipped physical Bey."""
    if profile.get("active_copy") or profile.get("active_custom_bey"):
        return None, None
    iid = profile.get("active_bey_instance")
    return iid, P.owned_record(profile, iid) if iid else None


def info_instance(profile, blade):
    iid, state = equipped_corruption(profile)
    if not P.ready(state) or P.bey_id(blade) != state["bey_id"]:
        return None
    snapshot = blade.get("component_snapshot") or {}
    if snapshot.get("instance_id") and snapshot["instance_id"] != iid:
        return None
    return iid


async def private_send(ctx, **kwargs):
    """Prefix command messages cannot be ephemeral. Never expose this in a guild."""
    try:
        if ctx.guild is None:
            return await ctx.send(**kwargs)
        return await ctx.author.send(**kwargs)
    except discord.HTTPException:
        # DMs may be closed. The owner can run the command in a bot DM.
        return None


async def send_info_access(ctx, cog, blade, profile):
    iid = info_instance(profile, blade)
    if not iid or cog is None:
        return
    view = CorruptionInfoView(cog, ctx.author, iid)
    entry = P.instance(profile, iid)
    await private_send(ctx, embed=discord.Embed(
        title=f"{entry['name']} · Corruption",
        description="Your fused Bey's private progression menu.",
        colour=0x50002E), view=view)


class CorruptionInfoView(discord.ui.View):
    def __init__(self, cog, user, iid):
        super().__init__(timeout=180)
        self.cog, self.user, self.iid = cog, user, iid

    @discord.ui.button(label="Corruption", emoji="🌑", style=discord.ButtonStyle.secondary)
    async def open_panel(self, interaction, button):
        if interaction.user.id != self.user.id:
            return await interaction.response.send_message("Not your menu.", ephemeral=True)
        # Component acknowledgement must precede even a slow profile read.
        await interaction.response.defer()
        try:
            profile = await get_user(self.user.id)
            iid, state = equipped_corruption(profile)
            if iid != self.iid or not P.ready(state):
                return await interaction.followup.send(
                    "Equip the fused Bey and reopen ;info.", ephemeral=True)
            panel = CorruptionPanel(self.cog, self.user, profile)
            await interaction.edit_original_response(embed=panel.embed(profile), view=panel)
        except Exception:
            log.exception("Could not open Corruption panel")
            return await interaction.followup.send("Unable to open Corruption. Please retry.", ephemeral=True)
        self.stop()


class ConfirmUpgrade(discord.ui.View):
    def __init__(self, panel, action, expected):
        super().__init__(timeout=60)
        self.panel, self.action, self.expected = panel, action, expected
        self.busy = False

    @discord.ui.button(label="Confirm sacrifice / upgrade", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, button):
        if interaction.user.id != self.panel.user.id:
            return await interaction.response.send_message("Not your confirmation.", ephemeral=True)
        if self.busy:
            return await interaction.response.send_message("Already processing.", ephemeral=True)
        self.busy = True
        await interaction.response.defer(ephemeral=True, thinking=True)
        iid = self.panel.iid
        battle = self.panel.cog.bot.get_cog("Battle")
        uid = interaction.user.id
        if uid in self.panel.cog._active or (battle and
                (uid in battle.active_battles or uid in battle.pending_picks)):
            self.stop()
            return await interaction.followup.send("Finish your current battle before upgrading.", ephemeral=True)
        def apply(p):
            if equipped_corruption(p)[0] != iid:
                raise P.CorruptionError("Equip the same Bey and reopen this panel.")
            if self.action == "form":
                return P.upgrade_form(p, iid, self.expected)
            if self.action == "boost":
                return P.upgrade_boost(p, iid, self.expected)
            expected_clones = self.expected.get("clones") if isinstance(self.expected, dict) else None
            if self.action == "turbo":
                return P.ascend_turbo(p, iid, expected_clones=expected_clones)
            return P.ascension(p, iid, expected_clones=expected_clones)
        try:
            await mutate_user(interaction.user.id, apply)
        except P.CorruptionError as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
        except Exception:
            log.exception("Corruption upgrade failed")
            await interaction.followup.send("Unable to confirm upgrade. Reopen the panel to check your latest form.", ephemeral=True)
        else:
            await interaction.followup.send("✅ Corruption upgraded. Use `;info` to see the new form.", ephemeral=True)
        finally:
            self.stop()


class CorruptionPanel(discord.ui.View):
    def __init__(self, cog, user, profile):
        super().__init__(timeout=180)
        self.cog, self.user = cog, user
        self.iid, st = equipped_corruption(profile)
        self.form_at_open = int(st["form"]) if st else 0
        self.boost_at_open = P.boost_level(st) if st else 0
        self.feed.disabled = not P.ready(st) or self.form_at_open >= 7
        self.boost.disabled = not P.ready(st) or not self.boost_at_open or self.boost_at_open >= 10
        cs_unavailable = not P.ready(st) or self.form_at_open != 7 or bool(st and st.get("cs"))
        missing = P.missing_exclusives(st or {})
        self.ascend.disabled = cs_unavailable or bool(missing)
        self.challenge.disabled = cs_unavailable or not missing
        self.turbo.disabled = (not P.ready(st) or self.form_at_open != 7
                               or not bool(st and st.get("cs")) or bool(st and st.get("cs_turbo")))

    def embed(self, profile):
        entry = P.instance(profile, self.iid)
        state = P.owned_record(profile, self.iid)
        e = discord.Embed(title="🌑 Corruption", colour=0x50002E)
        if not entry or not state:
            e.description = "Equip the winning Bey and defeat Unknown through Story Mode to inherit Corruption."
            return e
        e.description = f"**{entry['name']}**"
        if not P.ready(state):
            e.add_field(name="Fusion", value=f"Completes <t:{int(P.fusion_ready_at(state))}:R>", inline=False)
            return e
        f = P.form(state)
        e.add_field(name="Form", value=f.code)
        e.add_field(name="Activation", value=f"{f.hits} hits")
        e.add_field(name="Duration", value=f"{f.turns} turns")
        if f.stamina_cost_mult > 1:
            e.add_field(name="Stamina cost", value=f"{f.stamina_cost_mult:g}× normal paid actions")
        e.add_field(name="Combat", value=f"+{round((f.stat_mult-1)*100)}% combat stats (excluding HP) · {f.move_mult:g}× move power", inline=False)
        if self.form_at_open < 7:
            nxt = P.FORMS[self.form_at_open]
            count = P.copies_available(profile, state["bey_id"], (self.iid,))
            e.add_field(name=f"Next: {nxt.code}", value=f"{count:,}/{nxt.copies:,} eligible duplicate copies", inline=False)
        level = P.boost_level(state)
        essence = int(profile.get(P.ESSENCE_KEY, 0) or 0)
        e.add_field(name="Corruption Boost", value=f"Lv {level}/10 · +{level*7}% combat stats (excluding HP)" if level else "Locked until FC")
        e.add_field(name="Dark Essence", value=f"{essence:,}")
        if 0 < level < 10:
            e.add_field(name="Next Boost", value=f"{level*10} Essence")
        if self.form_at_open == 7 and not state.get("cs"):
            missing = P.missing_exclusives(state)
            roster = P.exclusive_roster()
            e.add_field(name=f"CS Ascension · {len(roster)-len(missing)}/{len(roster)} Exclusive Beys",
                        value="\n".join(f"{'❌' if bid in missing else '✅'} {name}" for bid, name in sorted(roster.items()))[:1000],
                        inline=False)
            quote = P.azeroth_sacrifice_quote(profile, self.iid)
            e.add_field(name="Azeroth sacrifice", value=f"{quote['total']}/5 · {quote['clones']} Clone(s) + {quote['originals']} eligible original(s)")
        elif self.form_at_open == 7 and state.get("cs") and not state.get("cs_turbo"):
            quote = P.azeroth_sacrifice_quote(profile, self.iid, turbo=True)
            e.add_field(name="CS Turbo Ascension",
                        value=f"{quote['total']}/{P.TURBO_SACRIFICE} Azeroth sacrifices · "
                              f"{quote['clones']} Clone(s) + {quote['originals']} eligible original(s). "
                              "40 turns · 2× stamina cost.", inline=False)
        return e

    async def interaction_check(self, interaction):
        if interaction.user.id != self.user.id:
            await interaction.response.send_message("Not your menu.", ephemeral=True)
            return False
        # Never wait for a database read before acknowledging an interaction.
        # Each action loads and validates the same physical Bey after defer.
        return True

    async def _profile_for_action(self, interaction):
        if interaction.user.id != self.user.id:
            await interaction.response.send_message("Not your menu.", ephemeral=True)
            return None
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            profile = await get_user(self.user.id)
        except Exception:
            log.exception("Could not load Corruption profile")
            await interaction.followup.send("Unable to load Corruption. Please retry.", ephemeral=True)
            return None
        iid, state = equipped_corruption(profile)
        if iid != self.iid or not P.ready(state):
            await interaction.followup.send(
                "Equip the fused Bey and reopen ;info.", ephemeral=True)
            return None
        return profile

    async def _confirm(self, interaction, action, expected, cost):
        await interaction.followup.send(cost + "\nThis cannot be undone.",
            view=ConfirmUpgrade(self, action, expected), ephemeral=True)

    @discord.ui.button(label="Corruption Upgrade", style=discord.ButtonStyle.danger)
    async def feed(self, interaction, button):
        profile = await self._profile_for_action(interaction)
        if profile is None:
            return
        if not 1 <= self.form_at_open < 7:
            return await interaction.followup.send("No normal upgrade available.", ephemeral=True)
        nxt = P.FORMS[self.form_at_open]
        await self._confirm(interaction, "form", self.form_at_open,
                            f"Sacrifice {nxt.copies} spare copies of this exact Bey to reach {nxt.code}?")

    @discord.ui.button(label="Corruption Boost Upgrade", style=discord.ButtonStyle.primary)
    async def boost(self, interaction, button):
        if await self._profile_for_action(interaction) is None:
            return
        await self._confirm(interaction, "boost", self.boost_at_open,
                            f"Spend {self.boost_at_open*10} Dark Essence to upgrade Boost?")

    async def _ascend_quote(self, interaction, *, turbo=False):
        profile = await self._profile_for_action(interaction)
        if profile is None:
            return
        state = P.owned_record(profile, self.iid)
        if turbo:
            if P.form(state) != P.CS:
                return await interaction.followup.send("Unlock CS first (or reopen the panel if already Turbo).", ephemeral=True)
        elif P.form(state).code != "MC" or P.missing_exclusives(state):
            return await interaction.followup.send("Reach MC and defeat every Exclusive Bey first.", ephemeral=True)
        cost = P.TURBO_SACRIFICE if turbo else P.CS_SACRIFICE
        quote = P.azeroth_sacrifice_quote(profile, self.iid, turbo=turbo)
        if quote["total"] < cost:
            return await interaction.followup.send(
                f"Need {cost} eligible Azeroth sacrifices; you have {quote['total']}. Earn clones in The Fallen Empire.", ephemeral=True)
        await self._confirm(interaction, "turbo" if turbo else "cs", {"clones": quote["use_clones"]},
                            f"Sacrifice {quote['use_clones']} Azeroth Clone(s) and {quote['use_originals']} original Azeroth Veyrath(s) to ascend to {'CS Turbo' if turbo else 'CS'}?")

    @discord.ui.button(label="Ascend to CS", style=discord.ButtonStyle.danger)
    async def ascend(self, interaction, button):
        await self._ascend_quote(interaction)

    @discord.ui.button(label="Ascend to CS Turbo", style=discord.ButtonStyle.danger)
    async def turbo(self, interaction, button):
        await self._ascend_quote(interaction, turbo=True)

    @discord.ui.button(label="Exclusive trial", style=discord.ButtonStyle.secondary)
    async def challenge(self, interaction, button):
        if interaction.user.id != self.user.id:
            return await interaction.response.send_message("Not your menu.", ephemeral=True)
        from .unknown import run_exclusive
        await run_exclusive(self.cog, interaction, self.iid)
