"""The Trial of the Abyss. All five fights use the standard BattleSession."""
from __future__ import annotations

import asyncio
import copy
import logging
import math
from uuid import uuid4

import discord

from utils import corruption_progress as P
from utils.database import get_user, mutate_user

log = logging.getLogger(__name__)

# Story-only definitions; never enter the collectible registry.
BASE = {
    "id": "STORY_UNKNOWN_REVENANT", "name": "Unknown",
    "rarity": "Exclusive", "type": "Balance", "spin_direction": "Left",
    "story_unknown": True,
    "description": "Unknown copies the opposing Bey's abilities, deals 50% more damage, and steals 3 battle stamina every third turn.",
    "image_url": "https://cdn.discordapp.com/attachments/1510856884943454208/1585919316535156826/unknown.png?ex=6b2f69f6&is=6b2e1876&hm=9a100f3fd189e9245e976f9382162b76d5519e4d064b3c7998c2c4a2d8af5b34&",
    "stats": {"hp": 410, "attack": 360, "defense": 400, "stamina": 320, "special": 280},
    "abilities": [],
    "special_move": {"name": "Abyssal Restoration", "hits": 1, "damage_per_hit": 280,
                     "total_damage": 280, "true_damage": True,
                     "description": "True damage; break 50% enemy DEF for the next 3 turns, heal 299 HP, and prevent enemy Stamina HP healing for 3 turns."},
}
CORRUPTED = {
    **BASE, "id": "STORY_UNKNOWN_REVENANT_ABYSS", "name": "Unknown CM",
    "story_corrupted": True,
    "description": "Unknown fully unleashes the darkness. All base core stats are doubled; Abyssal Siphon steals 3 battle stamina every third turn.",
    "image_url": "https://cdn.discordapp.com/attachments/1510856884943454208/1585919354380357755/unknown_CM.png?ex=6b2f69ff&is=6b2e187f&hm=6befaf317e271660459422ea3363f8f460e779d7ccede69f392c70cb490ca6ed&",
    "stats": {stat: value * 2 for stat, value in BASE["stats"].items()},
}

TRIALS = (
    ("Trial of Power", "Void Longinus", "nightmare", "avatar_x003", "avatar_bb_dragoon"),
    ("Trial of Endurance", "Vanish Fafnir", "nightmare", "avatar_m002", "avatar_bb_wolborg"),
    ("Trial of Will", "Galactic Astral", "nightmare", "avatar_x002", "avatar_bb_omega_whisper"),
)


def original_bey(phase, opponent=None):
    # These are the authored level-100 boss stats, not collectible level-1 stats.
    blade = copy.deepcopy(BASE if phase == 1 else CORRUPTED)
    if opponent:
        # Compile the opponent's independent DSL/legacy abilities on Unknown's
        # own side, with his stats and counters. Do not copy special moves,
        # the opponent's owner/profile, or mutate the source definition.
        abilities = opponent.get("abilities") or []
        if not abilities and isinstance(opponent.get("ability"), dict):
            abilities = [opponent["ability"]]
        blade["abilities"] = copy.deepcopy(abilities)
        # Some roster abilities are native Python providers, not DSL rules.
        # Copy their passive kit selector, without their identity or Special.
        blade["unknown_copied_kit"] = {
            k: opponent[k] for k in ("dranzer_kit", "draciel_kit", "wolborg_kit")
            if opponent.get(k)
        }
        for ab in blade["abilities"]:
            if not isinstance(ab.get("rules"), list):
                continue
            # Burst finisher rules are the source Bey's actual Special (stored
            # in its second ability for legacy reasons), not a copied passive.
            kept = []
            for rule in ab["rules"]:
                # Signature-Special payloads are not copied abilities.
                # Stack spending remains copyable and augments Unknown's
                # own Special without replacing it.
                if rule.get("special_only"):
                    continue
                ops = rule.get("do") or []
                if any(isinstance(op, dict) and op.get("op") == "burst_finisher" for op in ops):
                    rule["do"] = [op for op in ops if not isinstance(op, dict) or op.get("op") != "burst_finisher"]
                    if not rule["do"]:
                        continue
                kept.append(rule)
            ab["rules"] = kept
    return blade, 0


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
                   *, name, difficulty, avatars=True, previous=None,
                   avatar_id=None, bit_beast_id=None):
    from cogs.battle.session import BattleSession
    from cogs.story.story_ai import GalacticTrialOpponent, LeagueOpponent, UnknownOpponent
    from utils.mastery_special import true_hits
    from cogs.battle.unknown_rules import is_unknown_blade
    from cogs.story.story_match import NPCFighter

    npc = NPCFighter(9017, name)
    if is_unknown_blade(opponent):
        controller_type = UnknownOpponent
    elif true_hits(opponent):  # Only the Trial of Will receives the mastered Astral.
        controller_type = GalacticTrialOpponent
    else:
        controller_type = LeagueOpponent
    controller = controller_type(npc, opponent, difficulty=difficulty, level=100, hp_gain=hp_gain,
                                 avatar_id=avatar_id, bit_beast_id=bit_beast_id)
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


async def settle_unknown_defeat(channel, uid, iid, winning_id, session, token=None):
    # A draw/technical failure is not a loss. An awarded NPC win, including
    # forfeit, is; no escaping the risk by forfeiting after seeing the opponent.
    if session.winner_id != int(session.npc_controller.key):
        return await channel.send("Unknown disappears. No Corruption inherited; your Bey survives.")
    destroyed = await mutate_user(uid, lambda p: P.destroy_losing_bey(p, iid, winning_id, token=token))
    if destroyed:
        return await channel.send(f"💀 **{destroyed}** was destroyed by Unknown. No Corruption inherited.")
    return await channel.send("Unknown wins. The battle's exact Bey is no longer in your inventory.")


async def _keep_risk_lease(uid, token):
    # A running encounter refreshes its lease; a process crash cannot reserve
    # an inventory copy forever. No player input is required to clear it.
    while True:
        await asyncio.sleep(60)
        try:
            await mutate_user(uid, lambda p: P.refresh_risk(p, token), touch=False)
        except P.CorruptionError:
            return
        except Exception:
            log.exception("Could not refresh Unknown risk lease")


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
    token = uuid4().hex
    lease_task = None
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
        try:
            await mutate_user(uid, lambda p: P.reserve_risk(p, iid, winning_id, token), touch=False)
        except P.CorruptionError as exc:
            return await interaction.followup.send(str(exc), ephemeral=True)
        lease_task = asyncio.create_task(_keep_risk_lease(uid, token))
        await interaction.followup.send("The Trial of the Abyss begins.", ephemeral=True)
        for title, opponent_name, difficulty, avatar_id, bit_beast_id in TRIALS:
            opponent, gain = build_opponent_blade(opponent_name)
            if title == "Trial of Will":
                from utils.mastery_special import for_abyssal_trial
                opponent = for_abyssal_trial(opponent)
            await channel.send(embed=discord.Embed(title=title, description=f"Face **{opponent_name}**.",
                                                    colour=0x452758))
            session = await _session(cog.bot, channel, player, blade, profile, opponent, gain,
                                     name=opponent_name, difficulty=difficulty, avatars=True,
                                     avatar_id=avatar_id, bit_beast_id=bit_beast_id)
            if not _clean_win(session, uid) or (title == "Trial of Endurance" and
                    session.stability_manager.stability[key] <= 0):
                await channel.send("The trial has ended. Begin again to challenge Unknown.")
                return
            await avatar_skills.end_match_for(uid)

        await channel.send(embed=discord.Embed(title="Unknown — The Fallen Blader",
            description="You have proven your strength. Now let us see whether your soul can endure the darkness.\nYour Bey is at risk: lose against Unknown and the exact equipped copy is destroyed.",
            colour=0x22002E).set_image(url=BASE["image_url"]))
        opponent, gain = original_bey(1, blade)
        first = await _session(cog.bot, channel, player, blade, profile, opponent, gain,
                               name="Unknown", difficulty="nightmare")
        if not _clean_win(first, uid):
            return await settle_unknown_defeat(channel, uid, iid, winning_id, first, token)
        await channel.send(embed=discord.Embed(title="Unknown — The Abyss Unleashed",
            description="Impressive. But that was merely the power I chose to restrain.\n"
                        "Your Bey recovers half of its missing HP, stamina and stability.",
            colour=0x79001D).set_image(url=CORRUPTED["image_url"]))
        opponent, gain = original_bey(2, blade)
        final = await _session(cog.bot, channel, player, blade, profile, opponent, gain,
                               name="Unknown CM", difficulty="grandmaster", previous=first)
        if not _clean_win(final, uid):
            return await settle_unknown_defeat(channel, uid, iid, winning_id, final, token)
        record, created, rejection = await mutate_user(uid, lambda p: P.settle_unknown_victory(
            p, iid, winning_id, token))
        if rejection:
            from .corruption_notifications import rejection_embed
            try:
                return await channel.send(embed=rejection_embed(rejection))
            finally:
                # The same durable DM can be retried by the worker, even if
                # the public channel is gone or the bot restarts after victory.
                try:
                    await cog.corruption_notifications.deliver_rejection(uid, token, recipient=player)
                except Exception:
                    log.exception("Rejection DM saved for retry")
        if created:
            await channel.send(embed=discord.Embed(title="Corruption inherited",
                description=f"**{entry['name']}** begins its 24-hour fusion.\n"
                            f"Corruption unlocks <t:{int(P.fusion_ready_at(record))}:R>.\n"
                            "You will receive a private DM once fusion completes. Use `;corruption` to track fusion privately and `;info` after fusion.",
                colour=0x79001D))
    except Exception:
        log.exception("Unknown encounter failed")
        await channel.send("The Trial of the Abyss ended unexpectedly.")
    finally:
        if lease_task:
            lease_task.cancel()
            await asyncio.gather(lease_task, return_exceptions=True)
            try:
                await mutate_user(uid, lambda p: P.release_risk(p, token), touch=False)
            except Exception:
                log.exception("Could not release Unknown risk lease; it will expire")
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
                        "Defeat Unknown in both phases to inherit Corruption for an eligible equipped Bey (24-hour fusion). Some Beys reject the dark power even after victory.\n\n"
                        "⚠️ **Risk:** a loss or forfeit against Unknown (either phase) permanently destroys the exact Bey you used. Trials and draws do not destroy it.\n"
                        "🌑 Unknown’s Special deals true damage and breaks 50% DEF for the next 3 turns. After every third turn, Unknown steals up to 3 battle stamina. After turn 10 of either phase, all your HP recovery is sealed. Battle Stamina recovery remains available.",
            colour=0x452758)

    @discord.ui.button(label="Accept Risk & Enter Trial", style=discord.ButtonStyle.danger)
    async def enter(self, interaction, button):
        if interaction.user.id != self.user.id:
            return await interaction.response.send_message("Not your menu.", ephemeral=True)
        await run_unknown(self.cog, interaction)
