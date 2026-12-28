"""Free-first Fallen Empire story and normal BattleSession challenge."""
from __future__ import annotations

import asyncio
import logging
from uuid import uuid4

import discord

from utils import fallen_empire as E
from utils.database import get_user, mutate_user
from .story_ai import LeagueOpponent, affordable

log = logging.getLogger(__name__)

BOSS_NAME = "Veyrath, Guardian of the Fallen Empire"
BOSS_LEVEL = 100
BOSS_ID = 9021
BEY_NAME = "Azeroth Veyrath"
BLADER_ID = "avatar_veyrath"
BIT_BEAST_ID = "avatar_bb_azeroth"
SCENES = (
    ("The Forgotten Empire",
     "After a long journey, you discover an empire abandoned by time. Its towering castle still stands, yet not a single soul remains within its walls.\n\n"
     "Once the mightiest kingdom of all, it now lies in eternal silence.\n\n*Something inside is waiting for you.*",
     "https://cdn.discordapp.com/attachments/1520321120123748432/1586794083060293683/15a53a2abd084ae5b8b1751a86e1846b.jpg?ex=6b3298a6&is=6b314726&hm=d44554c99acebfdacc2f2b14356fdd8d399c2c6c92fd0729128281bab9b0cae8&",
     "Enter the Empire"),
    ("The Legend of the Ancient Knight",
     "Deep within the abandoned empire, you discover a towering statue of an ancient knight holding a crown above his head.\n\n"
     "His name was Azeroth. A hero of the world, a mortal powerful enough to stand toe to toe with **NEMESIS ÆTHERION org**, Unknown, and Excalibur Ascendant.\n\n"
     "But mortals do not possess eternal life. Even the greatest legends must face their downfall.\n\nAnd so, the age of Azeroth came to an end.",
     "https://cdn.discordapp.com/attachments/1520321120123748432/1586794091302359200/3806b2512197244d61631641f2acfee8.jpg?ex=6b3298a8&is=6b314728&hm=f8cefd7dee05459f2cdf542f2e9ef8901e1424fd8a6f7e4604e3709913160c2f&",
     "Explore Further"),
    ("Guardian of the Fallen Empire",
     "As you approach the throne, thousands of ravens descend upon the ruins. A knight clad in black armor stands before you.\n\n"
     "**Veyrath:** “The Emperor may be gone, but his will lives on through me. I am his vessel, the eternal guardian of this fallen empire.”\n\n"
     "“If you seek even a fragment of his power, prove yourself worthy.”",
     "https://cdn.discordapp.com/attachments/1520321120123748432/1586794097111474307/44680ba32734b9e59ecd0d980d3b15b3.jpg?ex=6b3298a9&is=6b314729&hm=8a1bf399678de34646ba18ae208a8bb90bbded572fdffed100064ec975a128ff&",
     "Challenge Veyrath"),
)


class AzerothOpponent(LeagueOpponent):
    """OG IQ 5: respond to the actual committed move, only in this encounter."""

    reacts_to_committed_move = True
    # A boss-only head start makes either of the approved opening skills
    # affordable on round 1 (10 starting + the standard 15/turn).
    starting_bit_beast_energy = 10

    @property
    def iq(self):
        return 5

    @property
    def iq_label(self):
        return "OG IQ 5"

    @staticmethod
    def fallen_knight_needed(manager, key):
        s = manager.s
        sm = s.stamina_manager
        stability = s.stability_manager.stability.get(key, 100)
        return manager.round > 10 or sm.stamina.get(key, 0) <= 5 or stability <= 25

    def _fallen_knight_available(self, manager, key):
        return (self.fallen_knight_needed(manager, key)
                and manager.can_activate_bit_beast_skill(key, 3)[0])

    def _legal_after_recovery(self, session, move):
        """A reserved Fallen Knight heals before costs; don't waste a legal Attack."""
        from cogs.battle.special_gate import ready
        key = self.key
        manager = session.skills_manager
        if manager.blocked_move(key, move):
            return False
        if affordable(session, key, move):
            return True
        if not self._fallen_knight_available(manager, key):
            return False
        if move == "defense" and session.defense_locked_turns.get(key, 0) > 0:
            return False
        sm = session.stamina_manager
        if move == "special" and not ready(session, key, session.blades.get(key), sm.gauge.get(key, 0)):
            return False
        before = sm.stamina.get(key, 0)
        if before <= 0:   # recovery never resurrects an ended spin
            return False
        recovered = min(sm.cap_for(key), before + 10)
        return recovered >= sm.cost_for(key, move)

    async def choose(self, session):
        other = next((key for key in session.blades if key != self.key), None)
        player_move = session.moves.get(other)
        if player_move not in ("attack", "defense", "stamina", "charge", "special"):
            return None
        # The turn is already charged in a live session; the call is idempotent.
        session.skills_manager.on_turn_start(session.round)
        opponent_card = (getattr(session, "avatar_cards", {}) or {}).get(other) or {}
        opponent_skills = session.skills_manager.states.get(other)
        deathless_selected = (opponent_card.get("id") == "avatar_x002"
                              and opponent_skills is not None
                              and opponent_skills.blader_pending == 3)
        if deathless_selected:
            preferred = "defense"
        elif session.round > 4:
            preferred = "attack"
        elif player_move == "special":
            preferred = "special" if self._legal_after_recovery(session, "special") else "defense"
        else:
            preferred = {"attack": "attack", "defense": "stamina",
                         "stamina": "attack", "charge": "attack"}[player_move]
        # Deathless takes priority; otherwise Attack is preferred from
        # round 5. Fall back when the chosen move cannot legally be paid for.
        if self._legal_after_recovery(session, preferred):
            return preferred
        return "stamina"

    def select_signature_skills(self, manager, key):
        # Fixed one-use Blader schedule. A sealed or unaffordable skill is not
        # forced through; ordinary players' cooldown and cost checks stay live.
        slot = {1: 2, 2: 1, 4: 3}.get(manager.round)
        if slot is not None and manager.can_activate_blader_skill(key, slot)[0]:
            manager.select_blader_skill(key, slot)
        # Recovery always wins priority, including every affordable cast from
        # round 11 onward. Earlier turns bank energy unless recovery is urgent.
        if self._fallen_knight_available(manager, key):
            manager.select_bit_beast_skill(key, 3)
            if manager.round <= 10:
                return
        if manager.round == 1:
            other = manager.enemy(key)
            player_move = (getattr(manager.s, "moves", {}) or {}).get(other)
            # Execution punishes healing / defensive play; Authority supports
            # an attacking opening. Both are chosen via actual energy checks.
            preferred = (2, 1) if player_move in ("defense", "stamina") else (1, 2)
            for slot in preferred:
                if manager.can_activate_bit_beast_skill(key, slot)[0]:
                    manager.select_bit_beast_skill(key, slot)
                    break
            return

        if manager.round <= 10:
            return

        # After round 10, use any charged skill that still has value. Fallen
        # Knight above retains priority; then Dominion builds remaining stacks,
        # Raven's Omen can drain a recharged gauge, and the permanent Emperor
        # effect is not wasted on a duplicate cast.
        from cogs.battle import azeroth
        stacks = manager.s.ability.counters.get((key, azeroth.CONQUEST_COUNTER), 0)
        stack_cap = azeroth.conquest_limit(
            manager.s, key, azeroth.CONQUEST_COUNTER, 10)
        blader_slots = [2, 1, 3] if stacks < stack_cap else [1, 3]
        for slot in blader_slots:
            if slot == 3 and manager.effect(key, "veyrath_fallen_emperor"):
                continue
            if manager.can_activate_blader_skill(key, slot)[0]:
                manager.select_blader_skill(key, slot)
                break

        for slot in (2, 1):
            if manager.can_activate_bit_beast_skill(key, slot)[0]:
                manager.select_bit_beast_skill(key, slot)
                break


def build_vessel():
    from .story_match import build_opponent_blade, NPCFighter
    from cogs.avatar.avatar_engine import avatar_engine
    built = build_opponent_blade(BEY_NAME, level=BOSS_LEVEL)
    if not built or not avatar_engine.get_avatar(BLADER_ID) or not avatar_engine.get_avatar(BIT_BEAST_ID):
        raise E.EmpireError("The Fallen Empire is temporarily unavailable.")
    # Retain the canonical combat ID so the real, authored set pairing works.
    # The copied definition is never registered or granted as a collectible.
    blade, gain = built
    blade = dict(blade, name="Azeroth Veyrath · Vessel", story_azeroth_vessel=True)
    npc = NPCFighter(BOSS_ID, BOSS_NAME)
    controller = AzerothOpponent(npc, blade, difficulty="nightmare", level=BOSS_LEVEL,
                                hp_gain=gain, avatar_id=BLADER_ID, bit_beast_id=BIT_BEAST_ID)
    return npc, blade, controller


async def _renew(uid, token):
    while True:
        await asyncio.sleep(60)
        try:
            if not await mutate_user(uid, lambda p: E.renew(p, token), touch=False):
                return
        except Exception:
            log.exception("Could not renew Fallen Empire challenge lease")


def result_for(session, uid):
    if session is None or getattr(session, "technical_abort", False) or not getattr(session, "finished", False):
        return "abort"
    if session.winner_id == uid and not getattr(session, "corruption_forfeit", False):
        return "win"
    return "loss"


async def run_encounter(cog, interaction):
    from .unknown import _reserve, _release
    from .story_cog import player_blade
    from cogs.battle.session import BattleSession

    await interaction.response.defer(ephemeral=True)
    uid = int(interaction.user.id)
    battle = await _reserve(cog, interaction)
    if not battle:
        return
    token = uuid4().hex
    session = None
    reserved = False
    reservation = None
    lease = None
    try:
        await mutate_user(uid, E.recover_expired, touch=False)
        profile = await get_user(uid)
        if not E.free_available(profile) and E.passes(profile) < 1:
            await interaction.followup.send("Your free challenge has been used. Use /vote to earn 2 Azeroth Boss Battle Passes.", ephemeral=True)
            return
        built = await player_blade(uid)
        if not built:
            await interaction.followup.send("Equip a Beyblade first.", ephemeral=True)
            return
        blade, _copy = built
        npc, opponent, controller = build_vessel()
        session = await BattleSession.create(
            bot=cog.bot, channel=interaction.channel, p1=interaction.user, p2=npc,
            blade1=blade, blade2=opponent, ranked=False, npc_controller=controller,
            payout=False, spend_energy=True, avatars_enabled=True,
            profiles={str(uid): profile})
        # Reserve exactly once, after all prerequisites and session creation.
        reservation = await mutate_user(uid, lambda p: E.reserve(p, token), touch=False)
        reserved = True
        lease = asyncio.create_task(_renew(uid, token))
        battle.active_battles[uid] = session
        entry_notice = ("🎟️ Your first Azeroth challenge is free! No Battle Pass consumed."
                        if reservation == "free" else
                        "🎟️ One Azeroth Boss Battle Pass consumed. The challenge begins!")
        await interaction.followup.send(entry_notice, ephemeral=True)
        await session.run()
        await session.corruption_settled.wait()
    except E.EmpireError as exc:
        await interaction.followup.send(str(exc), ephemeral=True)
    except Exception:
        log.exception("Fallen Empire encounter failed")
        if not reserved:
            await interaction.followup.send("The challenge could not start. No attempt or pass was consumed.", ephemeral=True)
    finally:
        try:
            if reserved:
                outcome = result_for(session, uid)
                if outcome == "abort" and session is not None:
                    session.finished = True
                    if session.panel_msg:
                        try:
                            await session.panel_msg.edit(view=None)
                        except Exception:
                            log.debug("Unable to remove failed Fallen Empire battle panel")
                saved = False
                for attempt in range(3):
                    try:
                        saved = await mutate_user(uid, lambda p: E.settle(p, token, outcome))
                        break
                    except Exception:
                        log.exception("Fallen Empire reward settlement attempt failed")
                        if attempt < 2:
                            await asyncio.sleep(1)
                if saved:
                    text = {"win": "👑 **Veyrath defeated!** You obtained **1 Azeroth Clone**, worth one Azeroth sacrifice toward CS.",
                            "loss": "The guardian remains undefeated. No clone was awarded.",
                            "abort": ("The challenge ended unexpectedly. Your free challenge was restored."
                                      if reservation == "free" else
                                      "The challenge ended unexpectedly. Your Azeroth Battle Pass was returned.")}[outcome]
                    if reservation == "free" and outcome != "abort":
                        text += "\n🎟️ Your next challenge costs 1 Battle Pass. Use `/vote` to earn 2 Azeroth Boss Battle Passes."
                    try:
                        await interaction.channel.send(text)
                    except Exception:
                        log.exception("Fallen Empire result notice failed")
                else:
                    try:
                        await interaction.followup.send("The challenge could not be settled. Report this battle; do not retry until your reserved entry is recovered.", ephemeral=True)
                    except Exception:
                        pass
        finally:
            if lease:
                lease.cancel()
                await asyncio.gather(lease, return_exceptions=True)
            await _release(cog, battle, uid)


class FallenEmpireView(discord.ui.View):
    """Three owner-only scenes; an old scene's button can never jump twice."""
    def __init__(self, cog, user, profile, stage=None):
        super().__init__(timeout=300)
        self.cog, self.user, self.profile = cog, user, profile
        self.stage = (3 if E.story_seen(profile) else 0) if stage is None else stage
        self.busy = False
        label = SCENES[self.stage][3] if self.stage < 3 else "Challenge Veyrath"
        button = discord.ui.Button(label=label, style=discord.ButtonStyle.danger if self.stage >= 2 else discord.ButtonStyle.primary)
        button.callback = self.advance
        self.add_item(button)

    def embed(self):
        if self.stage < 3:
            title, description, url, _ = SCENES[self.stage]
        else:
            title, url = "Azeroth: The Fallen Empire", SCENES[2][2]
            description = "Veyrath guards the fallen empire. Challenge his vessel for a fragment of Azeroth's legacy."
        e = discord.Embed(title=title, description=description, colour=0x28232D)
        e.set_image(url=url)
        e.add_field(name="Battle Passes", value=str(E.passes(self.profile)), inline=True)
        e.add_field(name="Azeroth Clones", value=str(E.clones(self.profile)), inline=True)
        if self.stage >= 2:
            entry = "First challenge FREE · then 1 pass per attempt" if E.free_available(self.profile) else "1 pass per attempt"
            e.add_field(name="Entry and reward", value=f"{entry} · Victory: 1 Azeroth Clone. The original Bey never drops.", inline=False)
        e.set_footer(text="Use /vote to earn two Battle Passes. Clones are CS sacrifice material only.")
        return e

    async def advance(self, interaction):
        if interaction.user.id != self.user.id:
            return await interaction.response.send_message("Not your story. Open ;story yourself.", ephemeral=True)
        if self.busy:
            return await interaction.response.send_message("This scene is already being processed.", ephemeral=True)
        self.busy = True
        if self.stage < 2:
            view = FallenEmpireView(self.cog, self.user, self.profile, self.stage + 1)
            try:
                await interaction.response.edit_message(embed=view.embed(), view=view)
            except Exception:
                self.busy = False
                raise
            self.stop()
        else:
            try:
                await run_encounter(self.cog, interaction)
            finally:
                # Allow a new attempt from the last scene without replay, and
                # always validate the live pass balance at the actual start.
                self.busy = False
                try:
                    self.profile = await get_user(self.user.id)
                    if E.story_seen(self.profile):
                        self.stage = 3
                    if interaction.message:
                        await interaction.message.edit(embed=self.embed(), view=self)
                except Exception:
                    log.debug("Unable to refresh Fallen Empire story view")


async def open_fallen_empire(cog, interaction):
    await interaction.response.defer()
    await mutate_user(interaction.user.id, E.recover_expired, touch=False)
    profile = await get_user(interaction.user.id)
    view = FallenEmpireView(cog, interaction.user, profile)
    return await interaction.edit_original_response(embed=view.embed(), view=view)
