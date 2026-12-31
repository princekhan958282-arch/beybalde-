"""Story-only Unknown Org mechanics. No collectible or normal PvP can opt in."""
from __future__ import annotations

import random
import discord

ID = "STORY_UNKNOWN_ORG"
ART = "https://cdn.discordapp.com/attachments/1510856884943454208/1587849263986114782/file_00000000a9889211bfc3dfa4246afb30.png"
MAX_STAT = 4999
POWERS = (1.0, 1.0, 1.0, 1.0)
FROZEN = "time_frozen"
SPELLS = 12
SPELL_DAMAGE = 100
PAUSE_STAMINA = 8.0
COMPLETED = "unknown_org_completed"
REWARD = "Galactic Astral"


def blade():
    # Level-100 authored stats; HP uses the common 15:1 HP pool conversion.
    return {"id": ID, "name": "Unknown Org", "rarity": "Exclusive", "type": "Balance",
            "spin_direction": "Left", "story_unknown_org": True, "image_url": ART,
            "stats": {"hp": 999, "attack": MAX_STAT, "defense": MAX_STAT, "stamina": MAX_STAT, "special": MAX_STAT},
            "abilities": [], "description": "Four lives. Time Pause, Twelve Judgements and Divine Immunity.",
            "special_move": {"name": "Twelve Judgements", "hits": 12,
                             "damage_per_hit": 100, "total_damage": 1200, "true_damage": True}}


def is_blade(b):
    return bool(b and b.get("id") == ID and b.get("story_unknown_org") and not b.get("custom"))


def active(session, key):
    return is_blade((getattr(session, "blades", {}) or {}).get(key))


def stage(session):
    return getattr(session, "_org_stage", 0)


def stats(session, key):
    power = POWERS[stage(session)]
    return {s: int(MAX_STAT * power) for s in ("attack", "defense", "stamina")} | {"level": 100}


def boss_key(session):
    return next((key for key in session.blades if active(session, key)), None)


def initialize(session):
    key = boss_key(session)
    if key is None:
        return
    session._org_stage = 0
    session._org_next_pause = 3
    session._org_next_judgement = 2
    session._org_compressed = False
    session._org_pause_log = []
    session.type_gimmicks.types[key] = "divine"  # no ordinary random type morphs
    apply_stage(session, key)


def apply_stage(session, key):
    from .stamina_manager import max_stamina_for
    scaled = stats(session, key)
    session.battle_stats[key].update({s: scaled[s] for s in ("attack", "defense", "stamina")})
    session.base_stats[key].update({s: scaled[s] for s in ("attack", "defense", "stamina")})
    sm = session.stamina_manager
    sm._eff[key] = scaled
    sm.max_stamina[key] = max_stamina_for(scaled["stamina"])
    sm.stamina[key] = sm.cap_for(key)
    session.hp[key] = session.max_hp_per_player[key]
    session.stability_manager.stability[key] = session.stability_manager.max[key]
    session.finish_type.pop(key, None)


def restore_life(session, logs):
    # A raid advances the shared life once, after every lane has resolved.
    if getattr(session, "_org_raid", None) is not None:
        return False
    key = boss_key(session)
    if key is None or session.hp[key] > 0 or stage(session) >= len(POWERS) - 1:
        return False
    other = next(k for k in session.blades if k != key)
    if session.hp[other] <= 0:
        return False
    session._org_stage += 1
    apply_stage(session, key)
    logs.append(f"🌑 **Unknown Org — Stage {stage(session)+1}/4** — "
                f"Another life awakens. Power: **{POWERS[stage(session)]:.0%}**.")
    return True


class JudgementView(discord.ui.View):
    def __init__(self, uid, correct=None):
        super().__init__(timeout=45)
        self.uid = int(uid)
        self.correct = random.randint(1, SPELLS) if correct is None else correct
        self.answer = None
        for i in range(1, SPELLS+1):
            self.add_item(JudgementButton(i))

    async def interaction_check(self, interaction):
        if interaction.user.id != self.uid:
            await interaction.response.send_message("This judgement is not yours.", ephemeral=True)
            return False
        return True


class JudgementButton(discord.ui.Button):
    def __init__(self, i):
        super().__init__(label=f"{i:02d}", style=discord.ButtonStyle.secondary, row=(i-1)//4)
        self.i = i

    async def callback(self, interaction):
        view = self.view
        if view.answer is not None:
            return await interaction.response.send_message("Your answer is already locked.", ephemeral=True)
        view.answer = self.i
        try:
            await interaction.response.defer()
        finally:
            view.stop()


def judgement_damage(session, target, success):
    """A wrong choice has twelve true-damage spells, stopping at lethal HP."""
    if success:
        return 0
    from .combat_rules import commit_hp_damage
    total = 0
    for _ in range(SPELLS):
        total += commit_hp_damage(session, target, SPELL_DAMAGE)
    return total


async def resolve_judgement(session, target):
    if session.round >= session._org_next_judgement:
        session._org_next_judgement = session.round + 2
        view = JudgementView(target)
        msg = await session.channel.send(embed=discord.Embed(
            title="⏳ Twelve Judgements", colour=0x690019,
            description="Choose one of the twelve seals. One is safe. Any other seal unleashes twelve spells of 100 true damage each."), view=view)
        await view.wait()
        view.stop()
        try:
            await msg.edit(view=None)
        except Exception:
            pass
        # A timeout is not a wrong answer: don't destroy a physical asset
        # due to Discord latency or an abandoned interaction.
        if view.answer is None:
            await session._send_battle_notice("Judgement expired. The encounter ended safely.")
            session.technical_abort = True
            session.corruption_forfeit = True
            session.winner_id = session.loser_id = None
            session.finished = True
            await session._release_skills()
            session._done_event.set()
            session.corruption_settled.set()
            return
        landed = judgement_damage(session, target, view.answer == view.correct)
        if view.answer != view.correct:
            await session._send_battle_notice(f"🌑 **Twelve Judgements** — wrong seal. 12 × 100 true damage! ({landed:g} HP lost)")
        else:
            await session._send_battle_notice("✨ The correct seal dissolves all twelve spells.")
        from . import turbo_wings
        await turbo_wings.resolve_pending(session, [])
        if session.hp[target] <= 0:
            await session._end_battle()
            return

async def before_panel(session, resolve_frozen_round):
    """Run due events before giving further controls; never recurse during pause."""
    key = boss_key(session)
    if key is None or session.finished or getattr(session, "_org_compressed", False):
        return
    target = next(k for k in session.blades if k != key)
    await resolve_judgement(session, target)
    if session.finished:
        return
    if session.round >= session._org_next_pause:
        start = session.round
        session._org_compressed = True
        session._org_pause_log = []
        # Stamina loss is a single cost, not 8 on each of the three ticks.
        sm = session.stamina_manager
        sm.stamina[target] = max(0.0, round(sm.stamina[target] - PAUSE_STAMINA, 2))
        await session._send_battle_notice(f"⏳ **Time Pause** — time stops at Round {start}. Three strikes; 8 stamina lost.")
        try:
            for _ in range(3):
                if session.finished:
                    break
                session.moves = {key: "attack", target: FROZEN}
                session.skills_manager.on_turn_start(session.round)
                await resolve_frozen_round()
        finally:
            session._org_compressed = False
        # Three real round boundaries elapsed. Neither encounter ability
        # re-enters during the compressed turns; give the player a move next.
        session._org_next_pause = session.round + 3
        if not session.finished:
            chunks = session._org_pause_log
            details = "\n".join(chunks)
            await session._send_battle_notice(embed=discord.Embed(
                title=f"⏳ Time resumes — Round {session.round}",
                description=details[:3800] or "The three strikes have passed.", colour=0x690019))
            # Coalesce any Judgement(s) that came due while choices were frozen.
            await resolve_judgement(session, target)


def grant_reward(profile):
    """Persist completion and exactly one real Galactic Astral; defer if full."""
    from utils.inventory import can_add
    from utils.bey_components import reconcile
    if profile.get(COMPLETED):
        return claim_pending(profile)
    from utils.corruption_progress import REVISION
    profile[COMPLETED] = {"claimed": False}
    # Protect even a full-bag completion against a previously fetched save.
    profile[REVISION] = int(profile.get(REVISION, 0)) + 1
    return claim_pending(profile)


def claim_pending(profile):
    from utils.inventory import can_add
    from utils.bey_components import reconcile
    record = profile.get(COMPLETED)
    if not isinstance(record, dict) or record.get("claimed") or not can_add(profile):
        return False
    profile.setdefault("inventory", []).append(REWARD)
    reconcile(profile)
    record["claimed"] = True
    from utils.corruption_progress import REVISION
    profile[REVISION] = int(profile.get(REVISION, 0)) + 1
    return True
