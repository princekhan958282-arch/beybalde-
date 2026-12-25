"""Owner-only Corruption progression and explicit resource confirmations."""
from __future__ import annotations

import discord

from utils import corruption_progress as P
from utils.database import get_user, mutate_user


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
        await interaction.response.defer(ephemeral=True)
        iid = self.panel.iid
        battle = self.panel.cog.bot.get_cog("Battle")
        uid = interaction.user.id
        if uid in self.panel.cog._active or (battle and
                (uid in battle.active_battles or uid in battle.pending_picks)):
            self.stop()
            return await interaction.followup.send("Finish your current battle before upgrading.", ephemeral=True)
        def apply(p):
            if p.get("active_bey_instance") != iid:
                raise P.CorruptionError("Equip the same Bey and reopen this panel.")
            if self.action == "form":
                return P.upgrade_form(p, iid, self.expected)
            if self.action == "boost":
                return P.upgrade_boost(p, iid, self.expected)
            return P.ascension(p, iid)
        try:
            await mutate_user(interaction.user.id, apply)
        except P.CorruptionError as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
        else:
            await interaction.followup.send("✅ Corruption upgraded. Use `;corruption` for the new form.", ephemeral=True)
        finally:
            self.stop()


class CorruptionPanel(discord.ui.View):
    def __init__(self, cog, user, profile):
        super().__init__(timeout=180)
        self.cog, self.user = cog, user
        self.iid = profile.get("active_bey_instance")
        st = P.owned_record(profile, self.iid)
        self.form_at_open = int(st["form"]) if st else 0
        self.boost_at_open = P.boost_level(st) if st else 0
        self.feed.disabled = not P.ready(st) or self.form_at_open >= 7
        self.boost.disabled = not P.ready(st) or not self.boost_at_open or self.boost_at_open >= 10
        cs_unavailable = not P.ready(st) or self.form_at_open != 7 or bool(st and st.get("cs"))
        missing = P.missing_exclusives(st or {})
        self.ascend.disabled = cs_unavailable or bool(missing)
        self.challenge.disabled = cs_unavailable or not missing

    def embed(self, profile):
        entry = P.instance(profile, self.iid)
        state = P.owned_record(profile, self.iid)
        e = discord.Embed(title="🌑 Corruption", colour=0x50002E)
        if not entry or not state:
            e.description = "Equip the winning Bey and defeat Unknown through Story Mode to inherit Corruption."
            return e
        e.description = f"**{entry['name']}**"
        if not P.ready(state):
            e.add_field(name="Fusion", value=f"Completes <t:{int(state['ready_at'])}:R>", inline=False)
            return e
        f = P.form(state)
        e.add_field(name="Form", value=f.code)
        e.add_field(name="Activation", value=f"{f.hits} hits")
        e.add_field(name="Duration", value=f"{f.turns} turns")
        e.add_field(name="Combat", value=f"+{round((f.stat_mult-1)*100)}% stats · {f.move_mult:g}× move power", inline=False)
        if self.form_at_open < 7:
            nxt = P.FORMS[self.form_at_open]
            count = P.copies_available(profile, state["bey_id"], (self.iid,))
            e.add_field(name=f"Next: {nxt.code}", value=f"{count:,}/{nxt.copies:,} eligible duplicate copies", inline=False)
        level = P.boost_level(state)
        essence = int(profile.get(P.ESSENCE_KEY, 0) or 0)
        e.add_field(name="Corruption Boost", value=f"Lv {level}/10 · +{level*7}% stats" if level else "Locked until FC")
        e.add_field(name="Dark Essence", value=f"{essence:,}")
        if 0 < level < 10:
            e.add_field(name="Next Boost", value=f"{level*10} Essence")
        if self.form_at_open == 7 and not state.get("cs"):
            missing = P.missing_exclusives(state)
            roster = P.exclusive_roster()
            e.add_field(name=f"CS Ascension · {len(roster)-len(missing)}/{len(roster)} Exclusive Beys",
                        value="\n".join(f"{'❌' if bid in missing else '✅'} {name}" for bid, name in sorted(roster.items()))[:1000],
                        inline=False)
            e.add_field(name="Azeroth sacrifice", value=f"{P.copies_available(profile, P.AZEROTH_ID, (self.iid,))}/5")
        return e

    async def _confirm(self, interaction, action, expected, cost):
        if interaction.user.id != self.user.id:
            return await interaction.response.send_message("Not your menu.", ephemeral=True)
        await interaction.response.send_message(cost + "\nThis cannot be undone.",
            view=ConfirmUpgrade(self, action, expected), ephemeral=True)

    @discord.ui.button(label="Feed duplicates", style=discord.ButtonStyle.danger)
    async def feed(self, interaction, button):
        if not 1 <= self.form_at_open < 7:
            return await interaction.response.send_message("No normal upgrade available.", ephemeral=True)
        nxt = P.FORMS[self.form_at_open]
        await self._confirm(interaction, "form", self.form_at_open,
                            f"Sacrifice {nxt.copies} spare copies of this exact Bey to reach {nxt.code}?")

    @discord.ui.button(label="Upgrade Boost", style=discord.ButtonStyle.primary)
    async def boost(self, interaction, button):
        await self._confirm(interaction, "boost", self.boost_at_open,
                            f"Spend {self.boost_at_open*10} Dark Essence to upgrade Boost?")

    @discord.ui.button(label="Ascend to CS", style=discord.ButtonStyle.danger)
    async def ascend(self, interaction, button):
        await self._confirm(interaction, "cs", 7, "Sacrifice 5 Azeroth Veyraths to ascend to CS?")

    @discord.ui.button(label="Exclusive trial", style=discord.ButtonStyle.secondary)
    async def challenge(self, interaction, button):
        if interaction.user.id != self.user.id:
            return await interaction.response.send_message("Not your menu.", ephemeral=True)
        from .unknown import run_exclusive
        await run_exclusive(self.cog, interaction, self.iid)
