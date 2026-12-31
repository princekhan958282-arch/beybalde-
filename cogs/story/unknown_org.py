"""The new Trial of the Abyss: optional revelation, one dangerous four-life fight."""
from __future__ import annotations

import asyncio
import logging
from uuid import uuid4

import discord

from cogs.battle import unknown_org as O
from utils import corruption_progress as P
from utils.database import get_user, mutate_user
from .unknown import _reserve, _release, _session, _clean_win, _keep_risk_lease, settle_unknown_defeat

log = logging.getLogger(__name__)
INTRO = "Congratulations, mortal. You have reached my abyss. Now… it is time to face me."
IDENTITY = ("The one who reduced the Western Empire to ruins.\n"
            "The god who ended Azeroth's legend.\n\n"
            "As you enter the abyss, an ancient presence awakens.\n\n"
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
        built = await player_blade(uid, profile=profile)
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


def settle_raid_loss(profile, iid, bid, token):
    risk = profile.get(P.RISK_KEY) or {}
    if risk.get("iid") != iid or risk.get("token") != token:
        raise P.CorruptionError("Unknown Org raid reservation was lost.")
    return P.destroy_losing_bey(profile, iid, bid, token=token)


async def run_org_party(cog, interaction, players):
    """Every participating user opts in; all reservations are taken before combat."""
    from cogs.story.story_cog import player_blade
    from cogs.story.story_match import NPCFighter
    from cogs.story.story_ai import UnknownOrgOpponent
    from cogs.battle.session import BattleSession
    from cogs.battle.unknown_org_raid import UnknownOrgRaid, MAX_PARTY

    channel = interaction.channel
    battle = cog.bot.get_cog("Battle")
    ids = [int(p.id) for p in players]
    if (not battle or not 1 <= len(ids) <= MAX_PARTY or len(set(ids)) != len(ids)
            or any(uid in cog._active or uid in battle.active_battles
                   or uid in battle.pending_picks for uid in ids)):
        return await interaction.followup.send("A party member is already in battle or the party is unavailable.", ephemeral=True)
    # No await between checking and locking, so concurrent raid starts cannot
    # claim the same player. Lock exact inventory copies separately below.
    cog._active.update(ids)
    battle.pending_picks.update(ids)
    entries, leases, sessions = {}, {}, []
    try:
        for player in players:
            uid = int(player.id)
            profile = await get_user(uid)
            iid = profile.get("active_bey_instance")
            entry = P.instance(profile, iid)
            built = await player_blade(uid, profile=profile)
            if profile.get(O.COMPLETED):
                raise P.CorruptionError(f"{player.display_name} has already defeated Unknown Org.")
            if not built or not entry or profile.get("active_copy") or profile.get("active_custom_bey"):
                raise P.CorruptionError(f"{player.display_name} must equip an owned official Bey.")
            blade, _ = built
            bid = P.bey_id(blade)
            if not bid or P.bey_id({"name": entry["name"]}) != bid:
                raise P.CorruptionError(f"{player.display_name}'s equipped Bey changed. Please retry.")
            token = uuid4().hex
            await mutate_user(uid, lambda p: reserve_org(p, iid, bid, token), touch=False)
            entries[uid] = (iid, bid, token, profile, blade)
            leases[uid] = asyncio.create_task(_keep_risk_lease(uid, token))
        await interaction.followup.send("The raid party has entered the abyss.", ephemeral=True)
        if not await revelation(channel, players[0]):
            await channel.send("Revelation expired. All party Beys survive.")
            return
        for player in players:
            uid = int(player.id)
            _, _, _, profile, blade = entries[uid]
            npc = NPCFighter(9017, "Unknown Org")
            opponent = O.blade()
            ctrl = UnknownOrgOpponent(npc, opponent, difficulty="grandmaster", level=100, hp_gain=0)
            session = await BattleSession.create(
                bot=cog.bot, channel=channel, p1=player, p2=npc,
                blade1=blade, blade2=opponent, npc_controller=ctrl,
                payout=False, spend_energy=True, avatars_enabled=True, profiles={str(uid): profile})
            sessions.append(session)
        raid = UnknownOrgRaid(channel, sessions)
        for session in sessions:
            battle.active_battles[int(session.players[0].id)] = session
        outcome = await raid.run()
        messages = []
        if outcome == "win" and raid.stage == len(O.POWERS)-1 and raid.hp <= 0 and raid.alive:
            for player in players:
                uid = int(player.id)
                iid, bid, token, _, _ = entries[uid]
                try:
                    if str(uid) in raid.forfeited:
                        destroyed = await mutate_user(uid, lambda p: settle_raid_loss(p, iid, bid, token))
                        messages.append(f"{player.mention}: forfeited; **{destroyed}** destroyed." if destroyed else
                                        f"{player.mention}: forfeited; challenge Bey not found.")
                        continue
                    granted = await mutate_user(uid, lambda p: settle_org(p, iid, bid, token))
                    messages.append(f"{player.mention}: Galactic Astral " + ("granted." if granted else "saved; free an inventory slot and open ;story."))
                except Exception:
                    log.exception("Could not settle Unknown raid reward for %s", uid)
                    messages.append(f"{player.mention}: reward could not be recorded; contact an administrator.")
            await channel.send(embed=scene("Impressive, mortals. **What you faced was merely my shadow.**\n\n" +
                "\n".join(messages), "🌑 Abyssal Raid — Complete"))
        elif outcome == "loss" and not raid.alive:
            # Apply the loss to each opted-in exact physical copy, once. A
            # technical abort, timeout or simultaneous final-life draw is safe.
            for player in players:
                uid = int(player.id)
                iid, bid, token, _, _ = entries[uid]
                try:
                    destroyed = await mutate_user(uid, lambda p: settle_raid_loss(p, iid, bid, token))
                    messages.append(f"{player.mention}: **{destroyed}** destroyed." if destroyed else
                                    f"{player.mention}: the exact challenge Bey was not found.")
                except Exception:
                    log.exception("Could not record Unknown raid defeat for %s", uid)
                    messages.append(f"{player.mention}: result could not be recorded; contact an administrator.")
            await channel.send(embed=scene("The entire party fell.\n\n" + "\n".join(messages), "🌑 Abyssal Raid — Defeat"))
        else:
            await channel.send("The raid ended safely (draw, timeout or technical cancellation). No Beys were destroyed.")
    except P.CorruptionError as exc:
        await channel.send(f"Raid could not start: {exc} Every Bey survives.")
    except Exception:
        log.exception("Unknown Org party encounter failed")
        await channel.send("The raid ended unexpectedly. No further result was awarded.")
    finally:
        for session in sessions:
            if not session.finished:
                session.finished = True
                await session._release_skills()
        for lease in leases.values():
            lease.cancel()
        await asyncio.gather(*leases.values(), return_exceptions=True)
        for uid, (_, _, token, _, _) in entries.items():
            try:
                await mutate_user(uid, lambda p: P.release_risk(p, token), touch=False)
            except Exception:
                log.exception("Could not release Unknown Org raid reservation")
        for uid in ids:
            await _release(cog, battle, uid)


class RaidLobby(discord.ui.View):
    def __init__(self, cog, host):
        super().__init__(timeout=120)
        self.cog, self.host = cog, host
        self.players = {int(host.id): host}
        self.started = False
        self.message = None
        self._lock = asyncio.Lock()

    def embed(self):
        names = "\n".join(f"• {p.mention}" for p in self.players.values())
        return discord.Embed(title=f"🌑 Unknown Org Raid — {len(self.players)}/4",
            description="**Join & Accept Risk** to challenge Unknown Org with your equipped official Bey.\n"
            "Four lives at full power. One shared boss HP pool; everyone locks a move before the round resolves.\n"
            "If the whole team loses, every participant's exact challenge Bey is destroyed. A team victory rewards each participant who did not forfeit. A voluntary forfeit counts as a personal loss if the raid reaches a result. "
            "Technical cancellations, draws and timeouts are safe.\n\n"
            f"**Party**\n{names}", colour=0x690019)

    @discord.ui.button(label="Join & Accept Risk", style=discord.ButtonStyle.danger)
    async def join(self, interaction, _):
        await interaction.response.defer()
        uid = int(interaction.user.id)
        async with self._lock:
            if self.started or self.is_finished() or getattr(interaction.user, "bot", False):
                return await interaction.followup.send("This raid lobby is closed.", ephemeral=True)
            if uid in self.players:
                return await interaction.followup.send("You are already in this party.", ephemeral=True)
            if len(self.players) >= 4:
                return await interaction.followup.send("The raid party is full.", ephemeral=True)
            self.players[uid] = interaction.user
            await interaction.message.edit(embed=self.embed(), view=self)

    @discord.ui.button(label="Leave", style=discord.ButtonStyle.secondary)
    async def leave(self, interaction, _):
        await interaction.response.defer()
        uid = int(interaction.user.id)
        async with self._lock:
            if self.started or uid not in self.players:
                return await interaction.followup.send("You are not in this open lobby.", ephemeral=True)
            if uid == int(self.host.id):
                self.started = True
                self.stop()
                return await interaction.message.edit(content="Raid lobby cancelled. All Beys survive.", embed=None, view=None)
            self.players.pop(uid)
            await interaction.message.edit(embed=self.embed(), view=self)

    @discord.ui.button(label="Start Raid", style=discord.ButtonStyle.success)
    async def launch(self, interaction, _):
        await interaction.response.defer(ephemeral=True)
        async with self._lock:
            if int(interaction.user.id) != int(self.host.id):
                return await interaction.followup.send("Only the party leader can start.", ephemeral=True)
            if self.started or self.is_finished():
                return await interaction.followup.send("The raid is already starting.", ephemeral=True)
            self.started = True
            players = list(self.players.values())
            self.stop()
            try:
                await interaction.message.edit(content="The party enters the abyss.", embed=None, view=None)
            except Exception:
                pass
        await run_org_party(self.cog, interaction, players)

    async def on_timeout(self):
        async with self._lock:
            if not self.started:
                self.started = True
                if self.message:
                    try:
                        await self.message.edit(content="Raid lobby expired. All Beys survive.", embed=None, view=None)
                    except Exception:
                        pass


class UnknownOrgView(discord.ui.View):
    def __init__(self, cog, user):
        super().__init__(timeout=300)
        self.cog, self.user = cog, user
        self.opened = False

    def embed(self):
        return discord.Embed(title="🌑 Unknown's Return", colour=0x452758,
            description="Face Unknown Org directly, solo or in a raid of up to four players.\n\n"
            "⚠️ **Risk:** losing destroys your exact equipped Bey, including Corruption on that copy. "
            "All raid members must accept the risk. Technical cancellations and draws are safe.\n"
            "Unknown Org has four lives at full power, infinite stability, shared Time Pause every three rounds, "
            "and a random one-in-twelve Judgement every two rounds. One correct answer saves the entire party.\n"
            "Victory rewards Galactic Astral once per player. This story no longer grants Corruption.")

    @discord.ui.button(label="Accept Risk & Open Raid", style=discord.ButtonStyle.danger)
    async def enter(self, interaction, _):
        if interaction.user.id != self.user.id:
            return await interaction.response.send_message("Not your menu.", ephemeral=True)
        if self.opened:
            return await interaction.response.send_message("Open ;story again for another lobby.", ephemeral=True)
        self.opened = True
        await open_raid_lobby(self.cog, interaction)


async def open_raid_lobby(cog, interaction):
    view = RaidLobby(cog, interaction.user)
    await interaction.response.send_message(embed=view.embed(), view=view)
    view.message = await interaction.original_response()
