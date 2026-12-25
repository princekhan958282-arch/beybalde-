"""The Trial of the Abyss. All five fights use the standard BattleSession."""
from __future__ import annotations

import copy
import logging
import math
from uuid import uuid4

import discord

from utils import corruption_progress as P
from utils.database import get_user, mutate_user

log = logging.getLogger(__name__)

# NPC-only definitions intentionally stay OUT of the collectible roster.
# Abilities use existing AbilityEngine triggers and operations.
BASE = {
    "id": "STORY_UNKNOWN_REVENANT", "name": "Abyss Revenant",
    "rarity": "Exclusive", "type": "Balance", "spin_direction": "Left",
    "description": "Unknown's sealed dark side Bey. Its eclipse core feeds on lost balance.",
    "stats": {"hp": 90, "attack": 148, "defense": 142, "stamina": 140, "special": 165},
    "abilities": [
        {"name": "Eclipse Pressure", "trigger": "on_attack_hit", "rules": [
            {"when": "on_attack_hit", "do": [{"op": "enemy_lose_stability", "amount": 5}]}
        ], "description": "Successful attacks remove 5 opponent stability."},
        {"name": "Unbroken Will", "trigger": "on_low_hp", "rules": [
            {"when": "on_low_hp", "once": "battle", "if": [{"cond": "hp_below_pct", "value": 50}],
             "do": [{"op": "reduce_damage_pct_turns", "value": 20, "turns": 3},
                    {"op": "heal_pct", "value": 5}]}
        ], "description": "Below half HP, restore 5% HP and reduce damage 20% for 3 turns once."},
    ],
    "special_move": {"name": "Eclipse Reckoning", "hits": 2, "damage_per_hit": [95, 70],
                     "total_damage": 165, "flavour_texts": ["The sealed eclipse tears open."]},
}
CORRUPTED = {
    **BASE, "id": "STORY_UNKNOWN_REVENANT_ABYSS", "name": "Abyss Revenant — Unleashed",
    "story_corrupted": True,
    "description": "The eclipse seal is broken; its full corrupted power is unleashed.",
    "stats": {"hp": 94, "attack": 175, "defense": 160, "stamina": 165, "special": 210},
    "abilities": [
        {"name": "Abyssal Collapse", "trigger": "on_attack_hit", "rules": [
            {"when": "on_attack_hit", "do": [{"op": "enemy_lose_stability", "amount": 8},
                                           {"op": "drain_stamina", "value": 1}]}
        ], "description": "Each successful attack drains stability and stamina."},
        {"name": "Devouring Darkness", "trigger": "on_take_damage", "rules": [
            {"when": "on_take_damage", "if": [{"cond": "counter_below", "name": "abyss_devour", "value": 3}],
             "do": [{"op": "gain_counter", "name": "abyss_devour", "amount": 1, "max": 3},
                    {"op": "buff", "stat": "attack", "pct": 8, "turns": 99},
                    {"op": "buff", "stat": "defense", "pct": 8, "turns": 99}]}
        ], "description": "The first three damaging hits received each grant +8% ATK/DEF."},
        {"name": "End of Light", "trigger": "on_special", "rules": [
            {"when": "on_special", "do": [{"op": "enemy_lose_stability", "amount": 10}]}
        ], "description": "Special removes 10 additional stability."},
    ],
    "special_move": {"name": "End of Light", "hits": 3, "damage_per_hit": [80, 70, 85],
                     "total_damage": 235, "pierce_defense_pct": 15,
                     "flavour_texts": ["Unknown's darkness devours the stadium."]},
}

TRIALS = (
    ("Trial of Power", "Void Longinus", "nightmare", True),
    ("Trial of Endurance", "Vanish Fafnir", "nightmare", True),
    ("Trial of Will", "Phantom X", "nightmare", False),
)


def original_bey(phase):
    from utils.bey_levels import stats_at
    blade = copy.deepcopy(BASE if phase == 1 else CORRUPTED)
    printed = blade["stats"]["hp"]
    blade["stats"] = stats_at(blade, 100, {})
    return blade, max(0, blade["stats"]["hp"] - printed)


def phase_recovery(previous, maximum, new_max):
    """Restore half of the missing resource, preserving the prior percentage."""
    if maximum <= 0:
        return new_max
    ratio = min(1.0, max(0.0, float(previous) / maximum))
    return new_max * (ratio + (1 - ratio) * 0.5)


def carry_over(previous, current, key):
    current.hp[key] = math.floor(phase_recovery(
        previous.hp[key], previous.max_hp_per_player[key], current.max_hp_per_player[key]))
    pm, cm = previous.stamina_manager, current.stamina_manager
    cm.stamina[key] = phase_recovery(pm.stamina[key], pm.cap_for(key), cm.cap_for(key))
    ps, cs = previous.stability_manager, current.stability_manager
    cs.stability[key] = math.floor(phase_recovery(ps.stability[key], ps.max[key], cs.max[key]))


async def _session(bot, channel, player, blade, profile, opponent, hp_gain,
                   *, name, difficulty, avatars=True, previous=None):
    from cogs.battle.session import BattleSession
    from cogs.story.story_ai import LeagueOpponent
    from cogs.story.story_match import NPCFighter

    npc = NPCFighter(9017, name)
    controller = LeagueOpponent(npc, opponent, difficulty=difficulty, level=100, hp_gain=hp_gain)
    session = await BattleSession.create(
        bot=bot, channel=channel, p1=player, p2=npc, blade1=blade, blade2=opponent,
        ranked=False, npc_controller=controller, payout=False, spend_energy=True,
        avatars_enabled=avatars, profiles={str(player.id): profile})
    if previous is not None:
        carry_over(previous, session, str(player.id))
    battle = bot.get_cog("Battle")
    battle.active_battles[player.id] = session
    await session.run()
    await session.corruption_settled.wait()
    return session


def _clean_win(session, uid):
    return session.winner_id == uid and not getattr(session, "corruption_forfeit", False)


async def _reserve(cog, interaction):
    uid = int(interaction.user.id)
    battle = cog.bot.get_cog("Battle")
    if not battle or uid in cog._active or uid in battle.active_battles or uid in battle.pending_picks:
        await interaction.followup.send("You're already in a battle, or battles are unavailable.", ephemeral=True)
        return None
    cog._active.add(uid)
    battle.pending_picks.add(uid)
    return battle


async def _release(cog, battle, uid):
    from cogs.avatar import avatar_skills
    battle.active_battles.pop(uid, None)
    battle.pending_picks.discard(uid)
    cog.release(uid)
    await avatar_skills.end_match_for(uid)


async def run_unknown(cog, interaction):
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
    try:
        profile = await get_user(uid)
        iid = profile.get("active_bey_instance")
        entry = P.instance(profile, iid)
        built = await player_blade(uid)
        if not built or not entry or profile.get("active_copy") or profile.get("active_custom_bey"):
            return await interaction.followup.send("Equip an owned official Bey first.", ephemeral=True)
        blade, _ = built
        winning_id = P.bey_id(blade)
        if not winning_id or P.bey_id({"name": entry["name"]}) != winning_id or P.owned_record(profile, iid):
            return await interaction.followup.send("Choose an official Bey that has not inherited Corruption.", ephemeral=True)
        await interaction.followup.send("The Trial of the Abyss begins.", ephemeral=True)
        for title, opponent_name, difficulty, avatars in TRIALS:
            opponent, gain = build_opponent_blade(opponent_name)
            await channel.send(embed=discord.Embed(title=title, description=f"Face **{opponent_name}**.",
                                                    colour=0x452758))
            session = await _session(cog.bot, channel, player, blade, profile, opponent, gain,
                                     name=opponent_name, difficulty=difficulty, avatars=avatars)
            if not _clean_win(session, uid) or (title == "Trial of Endurance" and
                    session.stability_manager.stability[key] <= 0):
                await channel.send("The trial has ended. Begin again to challenge Unknown.")
                return
            await avatar_skills.end_match_for(uid)

        await channel.send(embed=discord.Embed(title="Unknown — The Fallen Blader",
            description="You have proven your strength. Now let us see whether your soul can endure the darkness.",
            colour=0x22002E))
        opponent, gain = original_bey(1)
        first = await _session(cog.bot, channel, player, blade, profile, opponent, gain,
                               name="Unknown", difficulty="nightmare")
        if not _clean_win(first, uid):
            return await channel.send("Unknown disappears into the shadows. No Corruption inherited.")
        await channel.send(embed=discord.Embed(title="Unknown — The Abyss Unleashed",
            description="Impressive. But that was merely the power I chose to restrain.\n"
                        "Your Bey recovers half of its missing HP, stamina and stability.",
            colour=0x79001D))
        opponent, gain = original_bey(2)
        final = await _session(cog.bot, channel, player, blade, profile, opponent, gain,
                               name="Unknown", difficulty="grandmaster", previous=first)
        if not _clean_win(final, uid):
            return await channel.send("The darkness rejects your Bey. No Corruption inherited.")
        record, created = await mutate_user(uid, lambda p: P.begin_fusion(p, iid, winning_id))
        if created:
            await channel.send(embed=discord.Embed(title="Corruption inherited",
                description=f"**{entry['name']}** begins its 48-hour fusion.\n"
                            f"Corruption unlocks <t:{int(record['ready_at'])}:R>.\n"
                            "Use `;corruption` to track fusion privately and `;info` after fusion.",
                colour=0x79001D))
    except Exception:
        log.exception("Unknown encounter failed")
        await channel.send("The Trial of the Abyss ended unexpectedly.")
    finally:
        await _release(cog, battle, uid)


async def run_exclusive(cog, interaction, iid):
    """MC players can face otherwise hard-to-find Exclusive roster Beys."""
    from cogs.story.story_cog import player_blade
    from cogs.story.story_match import build_opponent_blade

    await interaction.response.defer(ephemeral=True)
    player = interaction.user
    uid = int(player.id)
    battle = await _reserve(cog, interaction)
    if not battle:
        return
    try:
        profile = await get_user(uid)
        st = P.owned_record(profile, iid)
        if profile.get("active_bey_instance") != iid or not P.ready(st) or int(st["form"]) != 7:
            return await interaction.followup.send("Equip the MC Bey first.", ephemeral=True)
        missing = P.missing_exclusives(st)
        if not missing:
            return await interaction.followup.send("Every Exclusive Bey has been defeated.", ephemeral=True)
        bid, name = next(iter(sorted(missing.items())))
        blade, _copy = await player_blade(uid)
        opponent, gain = build_opponent_blade(name)
        await interaction.followup.send(f"Exclusive trial: {name}", ephemeral=True)
        session = await _session(cog.bot, interaction.channel, player, blade, profile, opponent, gain,
                                 name=name, difficulty="grandmaster")
        if _clean_win(session, uid):
            reward = await mutate_user(uid, lambda p: P.record_win(
                p, iid, opponent_bey_id=bid, opponent_key=f"exclusive:{bid}", mode="story",
                receipt=uuid4().hex))
            await interaction.channel.send(f"✅ **{name}** defeated for CS. +{reward} Dark Essence.")
    except Exception:
        log.exception("Exclusive trial failed")
        await interaction.channel.send("The Exclusive trial ended unexpectedly.")
    finally:
        await _release(cog, battle, uid)


class UnknownView(discord.ui.View):
    def __init__(self, cog, user):
        super().__init__(timeout=300)
        self.cog, self.user = cog, user

    def embed(self):
        return discord.Embed(title="🌑 Unknown's Return",
            description="Complete the Trial of the Abyss: Power → Endurance → Will.\n"
                        "Defeat Unknown in both phases to inherit Corruption for your equipped Bey.",
            colour=0x452758)

    @discord.ui.button(label="Enter Trial of the Abyss", style=discord.ButtonStyle.danger)
    async def enter(self, interaction, button):
        if interaction.user.id != self.user.id:
            return await interaction.response.send_message("Not your menu.", ephemeral=True)
        await run_unknown(self.cog, interaction)
