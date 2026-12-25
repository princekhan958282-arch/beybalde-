"""Winter Stadium's solo Tala encounter: ordinary BattleSession, event payout."""
from __future__ import annotations

import logging
import time

from cogs.events import christmas_core as winter

log = logging.getLogger("beyblade_bot.christmas.tala")
TALA_IMAGE_URL = (
    "https://cdn.discordapp.com/attachments/1520321120123748432/"
    "1585383241060454591/IMG_d767e7f3-79f7-4bbc-acfb-351334dda4a4.jpg"
    "?ex=6b2d76b3&is=6b2c2533&hm=c10f9fd8c4e046c40d5556a3c3c195aaa74d8ff36413ebee4d6d706dce07d46a&"
)
BEY_ID = "wolborg_silver"
AVATAR_ID = "avatar_og_tala"
BIT_BEAST_ID = "avatar_bb_wolborg"
NPC_ID = 9002
LEVEL = 100
ATTEMPT_SECONDS = 2 * 3600
REWARD = {"coins": 50_000, "casino": 500, "winter_boxes": 1,
          "winter_coupons": 1, "title": "Winter Champion"}
_active: set[int] = set()


def build_controller(opponent, blade, hp_gain):
    from cogs.story.story_ai import LeagueOpponent

    class TalaOpponent(LeagueOpponent):
        # The existing Grandmaster decision preset is the genuine IQ 6 search.
        # Retain Nightmare's extra stability guard for this NPC alone.
        @property
        def decision_difficulty(self):
            return "grandmaster"

        async def choose(self, session):
            from cogs.battle import wolborg
            if wolborg.can_awaken(session, self.key):
                ok, message = wolborg.awaken(session, self.key)
                if ok:
                    await session.channel.send(message)
            return await super().choose(session)

    return TalaOpponent(opponent, blade, difficulty="nightmare", level=LEVEL,
                        hp_gain=hp_gain, avatar_id=AVATAR_ID, bit_beast_id=BIT_BEAST_ID)


def _claim_attempt(profile, now):
    """Keep the legacy persisted two-hour attempt gate; claim atomically."""
    daily = dict(profile.get("boss_daily") or {})
    if now - float(daily.get("tala", 0) or 0) < ATTEMPT_SECONDS:
        return False
    daily["tala"] = now
    profile["boss_daily"] = daily
    return True


def _grant_profile(profile, receipt):
    """Winter rewards, coins, trainer and Bey XP in one profile transaction."""
    from utils import bey_levels, trainer_levels, xp_boost
    receipts = profile.setdefault("tala_reward_receipts", {})
    if receipt in receipts:
        return receipts[receipt]
    cleared = list(profile.get("bosses_cleared") or [])
    first = "tala" not in cleared
    if first:
        cleared.append("tala")
    profile["bosses_cleared"] = cleared
    coins = REWARD["coins"] * (2 if first else 1)
    chips = REWARD["casino"] * (2 if first else 1)
    profile["coins"] = int(profile.get("coins", 0) or 0) + coins
    winter.grant_presents(profile, REWARD["winter_boxes"])
    winter.grant_winter_coupons(profile, REWARD["winter_coupons"])
    title = REWARD["title"]
    titles = list(profile.get("titles") or [])
    if title not in titles:
        titles.append(title)
    profile["titles"] = titles
    if not profile.get("equipped_title") and not profile.get("title"):
        profile["equipped_title"] = profile["title"] = title
    old_xp = int(profile.get("xp", 0) or 0)
    xp = xp_boost.apply(400, profile)
    profile["xp"] = old_xp + xp
    profile["level"] = trainer_levels.level_from_xp(profile["xp"])
    profile["coins"] += trainer_levels.level_up_payout(
        trainer_levels.level_from_xp(old_xp), profile["level"])
    blade = profile.get("active_beyblade")
    if blade and not profile.get("active_copy"):
        bey_levels.award(profile, blade, 1400)
    receipts[receipt] = {"coins": coins, "chips": chips}
    return receipts[receipt]


async def grant_victory(user_id, receipt):
    from utils.database import mutate_user
    from cogs.casino import casino_wallet

    result = await mutate_user(user_id, lambda p: _grant_profile(p, receipt))
    # Casino has a separate store. Its own atomic receipt makes a retry safe,
    # even if an interruption happened after the profile transaction.
    await casino_wallet.credit_once(user_id, result["chips"], receipt)
    return result


async def challenge(bot, interaction):
    """A single click starts a solo NPC battle (never a BossCog lobby)."""
    import discord
    from cogs.story.story_cog import player_blade
    from cogs.story.story_match import NPCFighter, build_opponent_blade
    from cogs.battle.session import BattleSession
    from cogs.avatar import avatar_skills
    from utils.database import mutate_user, get_user

    player = interaction.user
    uid = int(player.id)
    channel = interaction.channel
    await interaction.response.defer(ephemeral=True)
    if getattr(player, "bot", False) or not winter.is_earning_open(
            override=winter.load_event_state().get("override_phase")):
        return await interaction.followup.send("This challenge is unavailable.", ephemeral=True)
    battle = bot.get_cog("Battle")
    if battle is None:
        return await interaction.followup.send("Battle system is unavailable.", ephemeral=True)
    if uid in _active or uid in battle.active_battles or uid in battle.pending_picks:
        return await interaction.followup.send("You're already in a battle.", ephemeral=True)
    _active.add(uid)
    battle.pending_picks.add(uid)
    session = None
    started = False
    try:
        previous = (await get_user(uid)).get("boss_daily") or {}
        if time.time() - float(previous.get("tala", 0) or 0) < ATTEMPT_SECONDS:
            return await interaction.followup.send("You've faced Tala recently. Try again after two hours.", ephemeral=True)
        built = await player_blade(uid)
        if not built:
            return await interaction.followup.send("Equip a Beyblade first with `;equip <name>`.", ephemeral=True)
        blade, _copy = built
        opponent = build_opponent_blade(BEY_ID, level=LEVEL)
        if opponent is None:
            return await interaction.followup.send("Wolborg is unavailable.", ephemeral=True)
        npc_blade, hp_gain = opponent
        npc = NPCFighter(NPC_ID, "Tala (Wolborg)")
        ctrl = build_controller(npc, npc_blade, hp_gain)
        session = await BattleSession.create(
            bot=bot, channel=channel, p1=player, p2=npc, blade1=blade,
            blade2=npc_blade, ranked=False, npc_controller=ctrl,
            payout=False, spend_energy=True)
        if not await mutate_user(uid, lambda p: _claim_attempt(p, time.time())):
            return await interaction.followup.send("You've faced Tala recently. Try again after two hours.", ephemeral=True)
        battle.active_battles[uid] = session
        started = True
        # Discord message + user uniquely identify this encounter; each spawn
        # button offers a single attempt per user, even across callback retries.
        receipt = f"tala:{interaction.message.id}:{uid}"
        await interaction.followup.send("Your battle with Tala is starting!", ephemeral=True)
        await session.run()
        if session.winner_id == uid:
            rewards = await grant_victory(uid, receipt)
            await channel.send(embed=discord.Embed(
                title="🏆 Tala defeated!",
                description=f"{player.mention}\n🎁 +1 Winter Box · 🎟️ +1 Winter Coupon\n"
                            f"🏅 Winter Champion\n🪙 +{rewards['coins']:,} Beycoins · "
                            f"🎰 +{rewards['chips']:,} Casino chips",
                colour=0x4ECBFF))
    except Exception:
        log.exception("Tala challenge failed for %s", uid)
        await interaction.followup.send("The Tala battle ended unexpectedly.", ephemeral=True)
    finally:
        if battle.active_battles.get(uid) is session:
            battle.active_battles.pop(uid, None)
        battle.pending_picks.discard(uid)
        _active.discard(uid)
        if started:
            await avatar_skills.end_match_for(uid)
