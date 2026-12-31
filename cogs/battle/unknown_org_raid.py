"""One Unknown Org raid, up to four standard BattleSession combat lanes.

Each lane uses the normal resolver, its player's real skills, costs, cooldowns
and exact equipped Bey. A round is a barrier: all living players lock moves,
then resolve against the same life/HP/stamina snapshot. Only the coordinator
owns the boss pool, phase transitions, events, and final result.
"""
from __future__ import annotations

import asyncio
import logging
import random
import discord

from . import unknown_org as O
from .constants import BATTLE_TIMEOUT
from .combat_rules import recover_hp
from .purification import heal_amount

log = logging.getLogger(__name__)
MAX_PARTY = 4


class TeamJudgement(discord.ui.View):
    def __init__(self, keys, correct=None):
        super().__init__(timeout=45)
        self.keys = frozenset(str(k) for k in keys)
        self.correct = random.randint(1, O.SPELLS) if correct is None else correct
        self.answers = {}
        for i in range(1, O.SPELLS + 1):
            button = discord.ui.Button(label=f"{i:02d}", style=discord.ButtonStyle.secondary, row=(i-1)//4)

            async def callback(interaction, seal=i):
                key = str(interaction.user.id)
                if key not in self.keys or key in self.answers or self.is_finished():
                    return await interaction.response.send_message("You cannot choose another seal.", ephemeral=True)
                self.answers[key] = seal
                try:
                    await interaction.response.send_message("Your seal is locked.", ephemeral=True)
                finally:
                    if self.complete:
                        self.stop()
            button.callback = callback
            self.add_item(button)

    @property
    def complete(self):
        return self.keys == self.answers.keys()

    @property
    def success(self):
        return self.complete and self.correct in self.answers.values()


class UnknownOrgRaid:
    def __init__(self, channel, lanes):
        if not 1 <= len(lanes) <= MAX_PARTY:
            raise ValueError("A raid needs one to four players.")
        self.channel = channel
        self.lanes = {str(s.players[0].id): s for s in lanes}
        if len(self.lanes) != len(lanes):
            raise ValueError("Duplicate raid player.")
        self.boss = O.boss_key(lanes[0])
        if self.boss is None or any(O.boss_key(s) != self.boss for s in lanes):
            raise ValueError("Invalid raid opponent.")
        self.max_hp = lanes[0].max_hp_per_player[self.boss]
        self.hp = self.max_hp
        self.stamina = lanes[0].stamina_manager.stamina[self.boss]
        self.stage = 0
        self.round = 1
        self.next_pause = 3
        self.next_judgement = 2
        self.phase = "setup"
        self.outcome = None
        self.forfeited = set()
        self._ready = asyncio.Event()
        self.boss_move = None
        for s in lanes:
            s._org_raid = self

    @property
    def alive(self):
        return {k: s for k, s in self.lanes.items() if s.hp[k] > 0}

    def can_choose(self, session, key):
        return (self.phase == "choosing" and self.lanes.get(key) is session
                and not session.finished and session.hp[key] > 0
                and session.round == self.round and session.moves.get(key) is None)

    def move_locked(self, session, submitted_round):
        if self.phase == "choosing" and submitted_round == self.round and self.alive and all(
                s.moves.get(k) is not None for k, s in self.alive.items()):
            self._ready.set()

    def forfeit(self, key):
        """An explicit forfeit withdraws that player, not the entire raid."""
        key = str(key)
        if self.phase != "choosing" or key not in self.alive or self.outcome:
            return False
        self.forfeited.add(key)
        lane = self.lanes[key]
        lane.hp[key] = 0
        lane.corruption_forfeit = True
        if lane._current_view:
            lane._current_view.stop()
            lane._current_view = None
        if self.check_outcome() or all(s.moves.get(k) is not None for k, s in self.alive.items()):
            self._ready.set()
        return True

    def sync(self, session):
        if O.stage(session) != self.stage:
            session._org_stage = self.stage
            O.apply_stage(session, self.boss)
        session.hp[self.boss] = self.hp
        session.stamina_manager.stamina[self.boss] = self.stamina
        session.round = self.round

    def check_outcome(self):
        if not self.alive:
            self.outcome = "draw" if self.hp <= 0 and self.stage == len(O.POWERS)-1 else "loss"
        elif self.hp <= 0 and self.stage == len(O.POWERS)-1:
            self.outcome = "win"
        return self.outcome

    async def notice(self, *args, **kwargs):
        await self.channel.send(*args, **kwargs)

    async def close_controls(self):
        async def close_one(s):
            async with s._resolve_lock:
                if s._current_view:
                    s._current_view.stop()
                    s._current_view = None
                if s.panel_msg:
                    try:
                        await s.panel_msg.edit(view=None)
                    except Exception:
                        pass
                    s.panel_msg = None
        # Discord handles its channel rate limit; independent lane edits no
        # longer wait for each other. All controls close before combat resolves.
        await asyncio.gather(*(close_one(s) for s in self.lanes.values()))

    async def open_controls(self):
        from .session import _InChannelControlPanel
        self.phase = "choosing"
        self._ready.clear()
        for s in self.alive.values():
            self.sync(s)
        first = next(iter(self.alive.values()))
        self.boss_move = await first.npc_controller.choose(first)
        for key, s in self.alive.items():
            s.moves = {key: None, self.boss: self.boss_move}
            s.skills_manager.on_turn_start(self.round)
        await self.notice(embed=discord.Embed(
            title=f"🌑 Unknown Org • Raid Round {self.round}",
            description=f"Stage {self.stage+1}/4 • 100% power • Shared HP **{self.hp:,}/{self.max_hp:,}**\n"
                        f"Alive **{len(self.alive)}/{len(self.lanes)}** • Every surviving player must lock a move.\n"
                        "Use your own normal combat panel below.", colour=0x690019))
        async def post_one(key, s):
            if s.hp[key] <= 0:
                return
            view = _InChannelControlPanel(s)
            s._current_view = view
            card = await s._battle_card_file()
            embed = s._status_embed(f"⚔️ Round {self.round} • {s.players[0].display_name}")
            if card:
                embed.set_image(url="attachment://battle.jpg")
            try:
                s.panel_msg = await self.channel.send(embed=embed, file=card, view=view)
            except Exception:
                if not card:
                    raise
                s.panel_msg = await self.channel.send(
                    embed=s._status_embed(f"⚔️ Round {self.round} • {s.players[0].display_name}"), view=view)
        # Prepare/render in the bounded two-worker battle pool and overlap
        # independent uploads. Await every task even on failure so run() can
        # close every posted control before safely aborting the raid.
        results = await asyncio.gather(
            *(post_one(key, s) for key, s in self.alive.items()),
            return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result
        # The event can already have been set by fast players while panels post.
        await asyncio.wait_for(self._ready.wait(), timeout=BATTLE_TIMEOUT)

    async def wave(self, *, frozen=False):
        """Resolve exactly one shared real combat tick for every living player."""
        if self.outcome or not self.alive:
            return
        self.phase = "resolving"
        living = self.alive
        if not frozen and any(s.moves.get(k) is None for k, s in living.items()):
            raise RuntimeError("Raid round is not fully committed")
        start_hp = self.hp
        start_round = self.round
        move = "attack" if frozen else self.boss_move
        damages, resources, reports = [], [], []
        attacked = False
        for key, s in living.items():
            async with s._resolve_lock:
                self.sync(s)
                if frozen:
                    s.moves = {key: O.FROZEN, self.boss: move}
                    s.skills_manager.on_turn_start(self.round)
                else:
                    s.moves[self.boss] = move
                attacked |= s.moves[key] in ("attack", "special")
                s._raid_result_embed = None
                await s._resolve_round_inner()
                if getattr(s, "technical_abort", False):
                    raise RuntimeError("A raid combat lane aborted.")
                dealt = max(0, start_hp - s.hp[self.boss])
                damages.append(dealt)
                attacked |= dealt > 0
                resources.append(s.stamina_manager.stamina[self.boss])
                report = getattr(s, "_raid_result_embed", None)
                if report:
                    reports.append((s.players[0].display_name, (report.description or "")[:750]))
                elif s.hp[key] <= 0:
                    reports.append((s.players[0].display_name, "Knocked out."))
                for embed in getattr(s, "_round_corruption_embeds", ()):
                    await self.notice(embed=embed)
                s.moves = {key: None, self.boss: None}
        self.hp = max(0, start_hp - sum(damages))
        # The same boss action runs against each lane; pay it exactly once.
        self.stamina = max(resources) if move == "stamina" else min(resources)
        if move == "stamina" and not attacked and self.hp > 0:
            first = next(iter(living.values()))
            amount, _, _ = first.type_gimmicks.recovery(self.boss, first.stamina_manager._sta_stat(self.boss))
            self.hp, _ = recover_hp(self.hp, self.max_hp, heal_amount(first, self.boss, amount))
        self.round = start_round + 1
        if not self.check_outcome() and self.hp <= 0:
            self.stage += 1
            self.hp = self.max_hp
            # The ordinary life transition refills the divine stamina pool.
            first = next(iter(self.alive.values()))
            self.stamina = first.stamina_manager.cap_for(self.boss)
            await self.notice(f"🌑 **Unknown Org — Stage {self.stage+1}/4.** Another life awakens at 100% power.")
        for s in self.lanes.values():
            self.sync(s)
        embed = discord.Embed(title=f"⚔️ Raid Round {start_round} — {'Time Pause' if frozen else 'Complete'}",
            description=f"Unknown Org • Stage {self.stage+1}/4 • HP **{self.hp:,}/{self.max_hp:,}**\n"
                        f"Team damage this round: **{min(start_hp, sum(damages)):,}** • Alive **{len(self.alive)}/{len(self.lanes)}**",
            colour=0x690019)
        for name, report in reports:
            embed.add_field(name=name[:256], value=report or "Move resolved.", inline=False)
        await self.notice(embed=embed)

    async def judgement(self):
        if self.outcome or self.round < self.next_judgement:
            return
        self.phase = "judgement"
        self.next_judgement = self.round + 2
        view = TeamJudgement(self.alive)
        msg = await self.channel.send(embed=discord.Embed(title="⏳ Twelve Judgements",
            description="Each surviving player chooses one seal. If anyone chooses correctly, all twelve spells are cancelled for everyone. If all are wrong, each survivor takes 1,200 true damage.", colour=0x690019), view=view)
        try:
            await view.wait()
        finally:
            view.stop()
            try:
                await msg.edit(view=None)
            except Exception:
                pass
        if not view.complete:
            self.outcome = "abort"
            return
        for key, s in self.alive.items():
            O.judgement_damage(s, key, view.success)
        await self.notice("✨ One correct seal dissolved every spell for the whole team." if view.success else
                          "🌑 All seals were wrong. Twelve Judgements unleashed 1,200 true damage against each surviving challenger (before HP caps).")
        from . import turbo_wings
        for s in self.alive.values():
            await turbo_wings.resolve_pending(s, [])
        self.check_outcome()

    async def time_pause(self):
        if self.outcome or self.round < self.next_pause:
            return
        await self.notice(f"⏳ **Time Pause** — all surviving challengers freeze at Round {self.round}. Three strikes; 8 stamina lost each.")
        for key, s in self.alive.items():
            sm = s.stamina_manager
            sm.stamina[key] = max(0.0, round(sm.stamina[key]-O.PAUSE_STAMINA, 2))
        for _ in range(3):
            if self.outcome:
                break
            await self.wave(frozen=True)
        self.next_pause = self.round + 3
        if not self.outcome:
            await self.notice(f"⏳ Time resumes — Raid Round {self.round}.")
            await self.judgement()

    async def run(self):
        try:
            for s in self.lanes.values():
                if s._setup_log:
                    await self.notice(embed=discord.Embed(title=f"⚙️ {s.players[0].display_name} — Battle Setup",
                        description="\n".join(s._setup_log)[:4000], colour=0x690019))
            while not self.outcome:
                await self.open_controls()
                self.phase = "resolving"
                await self.close_controls()
                await self.wave()
                await self.judgement()
                await self.time_pause()
        except (asyncio.TimeoutError, TimeoutError):
            self.outcome = "abort"
        except Exception:
            log.exception("Unknown Org raid failed safely")
            self.outcome = "abort"
        finally:
            self.phase = "finished"
            await self.close_controls()
            for s in self.lanes.values():
                s.finished = True
                await s._release_skills()
                s._done_event.set()
                s.corruption_settled.set()
        return self.outcome
