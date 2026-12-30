"""The new Trial of the Abyss: optional revelation, one dangerous four-life fight."""
from __future__ import annotations

import asyncio
import logging
from uuid import uuid4

import discord

from cogs.battle import unknown_org as O
from utils import corruption_progress as P
from utils.database import get_user, mutate_user
from .unknown import TRIALS, _reserve, _release, _session, _clean_win, _keep_risk_lease, settle_unknown_defeat

log = logging.getLogger(__name__)
INTRO = "Congratulations, mortal. You have conquered my trials. Now… it is time to face me."
IDENTITY = ("The one who reduced the Western Empire to ruins.\n"
            "The god who ended Azeroth's legend.\n\n"
            "As the final Abyssal Trial concludes, an ancient presence awakens.\n\n"
            "**UNKNOWN — THE GOD BEYOND THE ABYSS**\n\n" + INTRO)
KNIGHT = (
    "Azeroth… the mortal who dared to challenge me. The knight who believed even gods could be brought to their knees.\n\n"
    "But power cannot change what he was. A fragile mortal, born of an insignificant species cursed with a fleeting existence.\n\n"
    "I reduced his empire to ashes. His people begged for salvation. The cries of children echoed through his kingdom, and Azeroth could do nothing to save them.\n\n"
    "Azeroth fell to his knees, not because his strength had failed him, but because he had lost his hope and his will to fight.\n\n"
    "By the time I ended his life, Azeroth was already broken.\n\n"
    "Now, mortal… I shall do to your world what I did to Azeroth's empire.\n\n"
    "Witness its end.")
ACCEPT = "Excellent. Show me what your power is worth."
REFUSE = "Leave? Who gave you permission to leave? The moment you entered my abyss, your fate was sealed.\n\n*The exit disappears.*"


def scene(description, title="🌑 Unknown Org"):
    return discord.Embed(title=title, description=description, colour=0x690019).set_image(url=O.ART)


class RevelationView(discord.ui.View):
    def __init__(self, player):
        super().__init__(timeout=120)
        self.uid = int(player.id)
        self.branch = None
        self.revealed = False

    async def interaction_check(self, interaction):
        if int(interaction.user.id) != self.uid:
            await interaction.response.send_message("This is not your encounter.", ephemeral=True)
            return False
        return True

    async def finish(self, interaction, branch, text):
        if self.branch is not None or (self.revealed and branch != "knight"):
            return await interaction.response.send_message("The story has already advanced.", ephemeral=True)
        self.branch = branch
        try:
            await interaction.response.edit_message(embed=scene(text), view=None)
        finally:
            self.stop()

    @discord.ui.button(label="Accept the challenge", emoji="⚔️", style=discord.ButtonStyle.danger)
    async def accept(self, interaction, _):
        await self.finish(interaction, "accept", ACCEPT)

    @discord.ui.button(label="Who are you?", emoji="❓", style=discord.ButtonStyle.secondary)
    async def who(self, interaction, _):
        if self.branch is not None or self.revealed:
            return await interaction.response.send_message("The story has already advanced.", ephemeral=True)
        self.revealed = True
        self.clear_items()
        button = discord.ui.Button(label="What happened to the knight?", emoji="❓",
                                   style=discord.ButtonStyle.secondary)
        async def knight(inter):
            await self.finish(inter, "knight", KNIGHT)
        button.callback = knight
        self.add_item(button)
        await interaction.response.edit_message(embed=scene(IDENTITY), view=self)

    @discord.ui.button(label="Refuse", emoji="🚪", style=discord.ButtonStyle.secondary)
    async def refuse(self, interaction, _):
        await self.finish(interaction, "refuse", REFUSE)


async def revelation(channel, player):
    view = RevelationView(player)
    message = await channel.send(embed=scene(INTRO, "🌑 ???"), view=view)
    await view.wait()
    view.stop()
    if view.branch is None:
        try:
            await message.edit(view=None)
        except Exception:
            pass
        return False
    return True


def reserve_org(profile, iid, bid, token):
    if profile.get(O.COMPLETED):
        raise P.CorruptionError("You have already defeated Unknown Org.")
    P.reserve_risk(profile, iid, bid, token, allow_corrupted=True)


def settle_org(profile, iid, bid, token):
    if profile.get(O.COMPLETED):
        return O.claim_pending(profile)
    risk = profile.get(P.RISK_KEY) or {}
    if risk.get("iid") != iid or risk.get("token") != token or not P.instance(profile, iid):
        raise P.CorruptionError("Unknown Org encounter reservation was lost.")
    if P.bey_id({"name": P.instance(profile, iid)["name"]}) != bid:
        raise P.CorruptionError("The exact challenge Bey is no longer owned.")
    return O.grant_reward(profile)


async def run_org(cog, interaction):
    from cogs.story.story_cog import player_blade
    from cogs.story.story_match import build_opponent_blade
    from cogs.avatar import avatar_skills
    await interaction.response.defer(ephemeral=True)
    player = interaction.user
    uid, key = int(player.id), str(player.id)
    channel = interaction.channel
    battle = await _reserve(cog, interaction)
    if not battle:
        return
    token = uuid4().hex
    lease = None
    try:
        profile = await get_user(uid)
        if profile.get(O.COMPLETED):
            return await interaction.followup.send("You have already defeated Unknown Org.", ephemeral=True)
        iid = profile.get("active_bey_instance")
        entry = P.instance(profile, iid)
        built = await player_blade(uid)
        if not built or not entry or profile.get("active_copy") or profile.get("active_custom_bey"):
            return await interaction.followup.send("Equip an owned official Bey first.", ephemeral=True)
        blade, _ = built
        bid = P.bey_id(blade)
        if not bid or P.bey_id({"name": entry["name"]}) != bid:
            return await interaction.followup.send("Equip the same official Bey and retry.", ephemeral=True)
        try:
            await mutate_user(uid, lambda p: reserve_org(p, iid, bid, token), touch=False)
        except P.CorruptionError as exc:
            return await interaction.followup.send(str(exc), ephemeral=True)
        lease = asyncio.create_task(_keep_risk_lease(uid, token))
        await interaction.followup.send("The Trial of the Abyss begins.", ephemeral=True)
        for title, opponent_name, difficulty, avatar_id, bit_beast_id in TRIALS:
            opponent, gain = build_opponent_blade(opponent_name)
            if title == "Trial of Will":
                from utils.mastery_special import for_abyssal_trial
                opponent = for_abyssal_trial(opponent)
            await channel.send(embed=discord.Embed(title=title,
                description=f"Face **{opponent_name}**.", colour=0x452758))
            session = await _session(cog.bot, channel, player, blade, profile, opponent, gain,
                name=opponent_name, difficulty=difficulty, avatars=True,
                avatar_id=avatar_id, bit_beast_id=bit_beast_id)
            if not _clean_win(session, uid) or (title == "Trial of Endurance" and
                    session.stability_manager.stability[key] <= 0):
                return await channel.send("The trial has ended. Begin again to challenge Unknown Org.")
            await avatar_skills.end_match_for(uid)
        if not await revelation(channel, player):
            return await channel.send("The revelation expired. Your Bey survives.")
        final = await _session(cog.bot, channel, player, blade, profile, O.blade(), 0,
                               name="Unknown Org", difficulty="grandmaster")
        if not _clean_win(final, uid):
            return await settle_unknown_defeat(channel, uid, iid, bid, final, token)
        if O.stage(final) != len(O.POWERS)-1:
            # A premature technical finish cannot generate the final reward.
            return await channel.send("Unknown Org's fourth life was not defeated. Your Bey survives.")
        granted = await mutate_user(uid, lambda p: settle_org(p, iid, bid, token))
        reward = ("🎁 **Galactic Astral** has been added to your inventory."
                  if granted else "🎁 **Galactic Astral** is saved for you. Free an inventory slot and open `;story` to claim it.")
        await channel.send(embed=scene(
            "Impressive, mortal. But do not mistake this victory for defeating a god.\n\n"
            "**What you faced was merely my shadow.**\n\n"
            "Grow stronger. Perhaps one day, you will face the real me.\n\n" + reward,
            "🌑 Abyssal Trials — Complete"))
    except Exception:
        log.exception("Unknown Org encounter failed")
        await channel.send("The Trial of the Abyss ended unexpectedly.")
    finally:
        if lease:
            lease.cancel()
            await asyncio.gather(lease, return_exceptions=True)
            try:
                await mutate_user(uid, lambda p: P.release_risk(p, token), touch=False)
            except Exception:
                log.exception("Could not release Unknown Org reservation")
        await _release(cog, battle, uid)


class UnknownOrgView(discord.ui.View):
    def __init__(self, cog, user):
        super().__init__(timeout=300)
        self.cog, self.user = cog, user

    def embed(self):
        return discord.Embed(title="🌑 Unknown's Return", colour=0x452758,
            description="Complete Power → Endurance → Will, then face Unknown Org.\n\n"
            "⚠️ **Risk:** losing or forfeiting against Unknown Org destroys your exact equipped Bey, "
            "including Corruption on that copy. Trial defeats, technical cancellations and draws are safe.\n"
            "Unknown Org has four lives, infinite stability, Time Pause every three rounds, and a "
            "random one-in-twelve Judgement every two rounds (wrong answer: 1,200 true damage).\n"
            "Victory rewards Galactic Astral once. This story no longer grants Corruption.")

    @discord.ui.button(label="Accept Risk & Enter Trial", style=discord.ButtonStyle.danger)
    async def enter(self, interaction, _):
        if interaction.user.id != self.user.id:
            return await interaction.response.send_message("Not your menu.", ephemeral=True)
        await run_org(self.cog, interaction)
