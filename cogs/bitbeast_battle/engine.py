"""Standalone Pokémon-style Bit Beast turn-based battle engine."""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Optional

from . import abilities
from .moves import MOVES, Move
from .species import BitBeastSpecies, compute_stats
from .types import effectiveness, effectiveness_note

STAGE_STATS = ("atk", "def", "spa", "spd", "spe")
CRIT_THRESHOLDS = (1 / 24, 1 / 8, 1 / 2, 1.0)
STATUS_IMMUNITIES: dict[str, set[str]] = {
    "burn": {"Fire"},
    "paralyze": {"Electric"},
    "poison": {"Poison", "Steel"},
    "freeze": {"Ice"},
}
STATUS_LABELS = {
    "burn": "Burned",
    "paralyze": "Paralyzed",
    "poison": "Poisoned",
    "freeze": "Frozen",
}


def stage_multiplier(stage: int) -> float:
    """Convert a stat stage (-6..+6) into a Pokémon stat multiplier."""
    s = max(-6, min(6, int(stage)))
    if s >= 0:
        return (2.0 + s) / 2.0
    return 2.0 / (2.0 - s)


@dataclass
class BattleMoveSlot:
    """Mutable per-battle PP wrapper around an immutable Move."""

    move: Move
    pp: int
    max_pp: int

    @classmethod
    def from_key(cls, key: str) -> "BattleMoveSlot":
        mv = MOVES[key]
        return cls(move=mv, pp=mv.pp, max_pp=mv.pp)


@dataclass
class BattleAction:
    """Action submitted by a player or AI for a turn."""

    kind: str                  # "move" | "switch" | "forfeit"
    index: int = 0             # move index (0..3) or team index (0..2)
    switch_idx: Optional[int] = None  # optional bench target for U-turn pivot


@dataclass
class BattleUnit:
    """Live combat instance of a Bit Beast inside a battle."""

    avatar_id: str
    name: str
    types: tuple[str, ...]
    level: int
    stars: int
    ability_key: str
    max_hp: int
    hp: int
    base_stats: dict[str, int]
    moves: list[BattleMoveSlot]
    stages: dict[str, int] = field(default_factory=lambda: {k: 0 for k in STAGE_STATS})
    status: Optional[str] = None
    protected: bool = False
    protect_heal_if_hit: float = 0.0
    protect_streak: int = 0
    charging_move_key: Optional[str] = None
    locked_move_key: Optional[str] = None
    lock_turns_remaining: int = 0
    ability_used: bool = False
    flinched: bool = False
    acted_this_turn: bool = False

    @property
    def fainted(self) -> bool:
        return self.hp <= 0

    def reset_volatile(self) -> None:
        """Clear volatile battle flags when switching out."""
        self.stages = {k: 0 for k in STAGE_STATS}
        self.protected = False
        self.protect_heal_if_hit = 0.0
        self.protect_streak = 0
        self.charging_move_key = None
        self.locked_move_key = None
        self.lock_turns_remaining = 0
        self.flinched = False

    def change_stage(self, stat: str, delta: int) -> int:
        """Modify a stat stage clamped to [-6, +6] and return actual change."""
        if stat not in self.stages or delta == 0:
            return 0
        old = self.stages[stat]
        new = max(-6, min(6, old + delta))
        self.stages[stat] = new
        return new - old

    def effective_stat(
        self,
        stat: str,
        *,
        ignore_negative: bool = False,
        ignore_positive: bool = False,
    ) -> int:
        """Compute current stat after stat stages."""
        base = self.base_stats[stat]
        stage = self.stages.get(stat, 0)
        if ignore_negative and stage < 0:
            stage = 0
        if ignore_positive and stage > 0:
            stage = 0
        return max(1, int(base * stage_multiplier(stage)))

    def effective_speed(self, tailwind: bool = False) -> int:
        """Compute current effective Speed including paralysis and Tailwind."""
        spd = float(self.effective_stat("spe"))
        if self.status == "paralyze":
            spd *= 0.5
        if tailwind:
            spd *= 2.0
        return max(1, int(spd))

    def heal(self, amount: int) -> int:
        """Restore HP up to max_hp and return actual amount healed."""
        if self.fainted or amount <= 0:
            return 0
        before = self.hp
        self.hp = min(self.max_hp, self.hp + amount)
        return self.hp - before

    @classmethod
    def from_species(
        cls,
        species: BitBeastSpecies,
        *,
        level: int = 50,
        stars: int = 1,
        move_keys: Optional[list[str]] = None,
    ) -> "BattleUnit":
        """Build a battle-ready BattleUnit from a species definition."""
        stats = compute_stats(species, level=level, stars=stars)
        chosen = move_keys or list(species.default_moves)
        valid_keys = [k for k in chosen if k in species.learnset][:4]
        while len(valid_keys) < 4:
            for dk in species.default_moves:
                if dk not in valid_keys:
                    valid_keys.append(dk)
                if len(valid_keys) >= 4:
                    break
        return cls(
            avatar_id=species.avatar_id,
            name=species.name,
            types=species.types,
            level=level,
            stars=stars,
            ability_key=species.ability_key,
            max_hp=stats["hp"],
            hp=stats["hp"],
            base_stats=stats,
            moves=[BattleMoveSlot.from_key(k) for k in valid_keys],
        )


@dataclass
class SideState:
    """State for one trainer/player side in a Bit Beast battle."""

    player_id: int
    display_name: str
    team: list[BattleUnit]
    is_ai: bool = False
    active_idx: int = 0
    reflect_turns: int = 0
    light_screen_turns: int = 0
    tailwind_turns: int = 0
    selected_action: Optional[BattleAction] = None

    @property
    def active(self) -> BattleUnit:
        return self.team[self.active_idx]

    def alive_indices(self) -> list[int]:
        return [i for i, u in enumerate(self.team) if not u.fainted]

    def bench_alive_indices(self) -> list[int]:
        return [i for i, u in enumerate(self.team) if i != self.active_idx and not u.fainted]

    def has_alive(self) -> bool:
        return any(not u.fainted for u in self.team)


class BitBeastBattle:
    """Turn-based Pokémon-style Bit Beast battle controller."""

    def __init__(
        self,
        side1: SideState,
        side2: SideState,
        *,
        mode: str = "1v1",
        equal_level: bool = False,
        rng: Optional[random.Random] = None,
    ) -> None:
        self.side1 = side1
        self.side2 = side2
        self.mode = mode
        self.equal_level = equal_level
        self.rng = rng or random.Random()
        self.turn: int = 0
        self.winner: Optional[int] = None
        self.pending_switch_sides: list[int] = []
        self.turn_log: list[str] = []

        abilities.on_switch_in(self, self.side1.active)
        abilities.on_switch_in(self, self.side2.active)

    def side(self, num: int) -> SideState:
        return self.side1 if num == 1 else self.side2

    def opponent_num(self, num: int) -> int:
        return 2 if num == 1 else 1

    def log(self, text: str) -> None:
        self.turn_log.append(text)

    @property
    def is_over(self) -> bool:
        return self.winner is not None

    def available_move_indices(self, side_num: int) -> list[int]:
        """Return move slot indices that currently have PP remaining."""
        unit = self.side(side_num).active
        if unit.locked_move_key:
            for idx, slot in enumerate(unit.moves):
                if slot.move.key == unit.locked_move_key and slot.pp > 0:
                    return [idx]
        if unit.charging_move_key:
            for idx, slot in enumerate(unit.moves):
                if slot.move.key == unit.charging_move_key:
                    return [idx]
        return [i for i, slot in enumerate(unit.moves) if slot.pp > 0]

    def apply_status(
        self,
        target: BattleUnit,
        status: str,
        *,
        source_label: str = "",
    ) -> bool:
        """Attempt to inflict a primary status condition on `target`."""
        if target.fainted or target.status is not None:
            return False
        if any(t in STATUS_IMMUNITIES.get(status, set()) for t in target.types):
            return False
        target.status = status
        by = f" from {source_label}" if source_label else ""
        self.log(f"⚠️ **{target.name}** was **{STATUS_LABELS[status]}**{by}!")
        return True

    def _deal_damage(
        self,
        defender: BattleUnit,
        raw_damage: int,
        *,
        attacker: Optional[BattleUnit] = None,
    ) -> int:
        """Apply damage, check lethal survival abilities, and run KO hooks."""
        if defender.fainted or raw_damage <= 0:
            return 0
        actual = min(defender.hp, raw_damage)
        defender.hp -= actual
        if defender.hp == 0:
            if abilities.on_lethal_damage(self, defender):
                abilities.on_damage_taken(self, defender)
                return actual
            self.log(f"💀 **{defender.name}** fainted!")
            if attacker is not None:
                abilities.on_ko(self, attacker, defender)
        else:
            abilities.on_damage_taken(self, defender)
        return actual

    def _switch_unit(self, side_num: int, target_idx: int, *, forced: bool = False) -> bool:
        side = self.side(side_num)
        if target_idx < 0 or target_idx >= len(side.team):
            return False
        if target_idx == side.active_idx or side.team[target_idx].fainted:
            return False
        outgoing = side.active
        outgoing.reset_volatile()
        side.active_idx = target_idx
        incoming = side.active
        verb = "sent out" if forced else "switched to"
        self.log(f"🔄 **{side.display_name}** {verb} **{incoming.name}**!")
        abilities.on_switch_in(self, incoming)
        return True

    def perform_forced_switch(self, side_num: int, target_idx: int) -> bool:
        """Complete a post-KO switch for a human player."""
        if side_num not in self.pending_switch_sides:
            return False
        if not self._switch_unit(side_num, target_idx, forced=True):
            return False
        self.pending_switch_sides.remove(side_num)
        return True

    def _check_battle_end(self) -> None:
        s1_alive = self.side1.has_alive()
        s2_alive = self.side2.has_alive()
        if not s1_alive and not s2_alive:
            self.winner = 0
        elif not s2_alive:
            self.winner = 1
        elif not s1_alive:
            self.winner = 2

    def _resolve_action_priority(
        self,
        side_num: int,
        action: BattleAction,
    ) -> tuple[int, int, float]:
        side = self.side(side_num)
        if action.kind == "switch":
            return (6, side.active.effective_speed(side.tailwind_turns > 0), self.rng.random())
        unit = side.active
        slot = self._resolve_move_slot(unit, action)
        priority = slot.move.priority if slot else 0
        eff_speed = unit.effective_speed(side.tailwind_turns > 0)
        return (priority, eff_speed, self.rng.random())

    def _resolve_move_slot(
        self,
        unit: BattleUnit,
        action: BattleAction,
    ) -> Optional[BattleMoveSlot]:
        forced_key = unit.charging_move_key or unit.locked_move_key
        if forced_key:
            for slot in unit.moves:
                if slot.move.key == forced_key:
                    return slot
        if 0 <= action.index < len(unit.moves):
            slot = unit.moves[action.index]
            if slot.pp > 0:
                return slot
        for slot in unit.moves:
            if slot.pp > 0:
                return slot
        return None

    def _can_act_with_status(self, unit: BattleUnit) -> bool:
        if unit.flinched:
            self.log(f"😵 **{unit.name}** flinched and couldn't move!")
            return False
        if unit.status == "freeze":
            if self.rng.random() < 0.20:
                unit.status = None
                self.log(f"❄️ **{unit.name}** thawed out!")
            else:
                self.log(f"🧊 **{unit.name}** is frozen solid!")
                return False
        if unit.status == "paralyze" and self.rng.random() < 0.25:
            self.log(f"⚡ **{unit.name}** is paralyzed and can't move!")
            return False
        return True

    def _apply_stage_list(
        self,
        unit: BattleUnit,
        stages: tuple[tuple[str, int], ...],
        *,
        prefix: str = "",
    ) -> None:
        labels = {
            "atk": "Attack",
            "def": "Defense",
            "spa": "Sp. Atk",
            "spd": "Sp. Def",
            "spe": "Speed",
        }
        for stat, delta in stages:
            applied = unit.change_stage(stat, delta)
            if applied > 0:
                self.log(f"📈 {prefix}**{unit.name}**'s {labels[stat]} rose (+{applied})!")
            elif applied < 0:
                self.log(f"📉 {prefix}**{unit.name}**'s {labels[stat]} fell ({applied})!")

    def _compute_damage(
        self,
        attacker: BattleUnit,
        defender: BattleUnit,
        attacker_side: SideState,
        defender_side: SideState,
        move: Move,
    ) -> tuple[int, float, bool]:
        """Compute damage, type effectiveness multiplier, and crit flag."""
        mult = effectiveness(move.move_type, defender.types)
        if mult == 0.0:
            return 0, 0.0, False

        crit_stage = abilities.modify_crit_stage(attacker, move, move.crit_stage)
        crit_prob = CRIT_THRESHOLDS[min(len(CRIT_THRESHOLDS) - 1, max(0, crit_stage))]
        is_crit = abilities.allow_crit(defender) and (self.rng.random() < crit_prob)

        atk_stat_key = "atk" if move.category == "physical" else "spa"
        def_stat_key = "def" if move.category == "physical" else "spd"

        atk_val = attacker.effective_stat(atk_stat_key, ignore_negative=is_crit)
        def_val = defender.effective_stat(
            def_stat_key,
            ignore_positive=is_crit or move.ignore_stages,
        )

        power = abilities.modify_attack_power(attacker, move, float(move.power))
        base_dmg = (((2 * attacker.level / 5.0 + 2.0) * power * (atk_val / def_val)) / 50.0) + 2.0

        if move.move_type in attacker.types:
            base_dmg *= 1.5
        base_dmg *= mult
        if is_crit:
            base_dmg *= 1.5
        if move.category == "physical" and attacker.status == "burn":
            base_dmg *= 0.5
        if not is_crit:
            if move.category == "physical" and defender_side.reflect_turns > 0:
                base_dmg *= 0.5
            elif move.category == "special" and defender_side.light_screen_turns > 0:
                base_dmg *= 0.5

        roll = self.rng.uniform(0.85, 1.00)
        damage = max(1, int(base_dmg * roll))
        damage = abilities.modify_incoming_damage(self, defender, mult, damage)
        return damage, mult, is_crit

    def _execute_status_move(
        self,
        attacker: BattleUnit,
        defender: BattleUnit,
        attacker_side: SideState,
        defender_side: SideState,
        move: Move,
    ) -> None:
        if move.protect:
            success_chance = 1.0 / (2 ** attacker.protect_streak)
            if self.rng.random() < success_chance:
                attacker.protected = True
                attacker.protect_heal_if_hit = move.protect_heal_if_hit
                attacker.protect_streak += 1
                self.log(f"🛡️ **{attacker.name}** protected itself!")
            else:
                attacker.protect_streak = 0
                self.log(f"❌ **{attacker.name}**'s {move.name} failed!")
            return

        if move.heal_pct > 0:
            healed = attacker.heal(max(1, int(round(attacker.max_hp * move.heal_pct))))
            if healed > 0:
                self.log(f"💚 **{attacker.name}** restored **{healed} HP**!")
            else:
                self.log(f"💚 **{attacker.name}**'s HP is already full!")

        if move.set_screen in ("reflect", "both"):
            attacker_side.reflect_turns = 5
            self.log(f"🧱 **{attacker_side.display_name}** put up **Reflect**!")
        if move.set_screen in ("light_screen", "both"):
            attacker_side.light_screen_turns = 5
            self.log(f"🔮 **{attacker_side.display_name}** put up **Light Screen**!")
        if move.set_tailwind:
            attacker_side.tailwind_turns = 4
            self.log(f"🌬️ A **Tailwind** whipped up behind **{attacker_side.display_name}**!")

        if move.self_stages:
            self._apply_stage_list(attacker, move.self_stages)

        if move.target_stages and not defender.fainted:
            if defender.protected:
                self.log(f"🛡️ **{defender.name}** protected itself!")
                return
            self._apply_stage_list(defender, move.target_stages)

        if move.status and not defender.fainted:
            if defender.protected:
                self.log(f"🛡️ **{defender.name}** protected itself!")
                return
            if move.move_type == "Electric" and "Ground" in defender.types:
                self.log(f"🚫 **{move.name}** doesn't affect **{defender.name}**!")
                return
            if not self.apply_status(defender, move.status, source_label=move.name):
                self.log(f"❌ **{move.name}** failed on **{defender.name}**!")

    def _execute_attack_move(
        self,
        attacker: BattleUnit,
        defender: BattleUnit,
        attacker_side: SideState,
        defender_side: SideState,
        move: Move,
        action: BattleAction,
    ) -> None:
        if defender.protected:
            self.log(f"🛡️ **{defender.name}** protected itself from **{move.name}**!")
            if defender.protect_heal_if_hit > 0:
                healed = defender.heal(max(1, int(round(defender.max_hp * defender.protect_heal_if_hit))))
                if healed > 0:
                    self.log(f"🌑 **{defender.name}**'s Obsidian Barrier restored **{healed} HP**!")
            return

        if move.break_screens and (defender_side.reflect_turns > 0 or defender_side.light_screen_turns > 0):
            defender_side.reflect_turns = 0
            defender_side.light_screen_turns = 0
            self.log(f"💥 **{move.name}** shattered the enemy's barriers!")

        damage, mult, is_crit = self._compute_damage(
            attacker, defender, attacker_side, defender_side, move
        )
        if mult == 0.0:
            self.log(f"🚫 **{move.name}** doesn't affect **{defender.name}**!")
            return

        if move.move_type == "Fire" and defender.status == "freeze":
            defender.status = None
            self.log(f"🔥 **{defender.name}** thawed out from the heat!")

        dealt = self._deal_damage(defender, damage, attacker=attacker)
        crit_txt = " **Critical Hit!**" if is_crit else ""
        eff_txt = effectiveness_note(mult)
        eff_suffix = f" ({eff_txt})" if eff_txt else ""
        self.log(
            f"⚔️ **{attacker.name}** used **{move.name}** for **{dealt} dmg**!{crit_txt}{eff_suffix}"
        )

        if move.reset_target_boosts and not defender.fainted:
            cleared = False
            for stat, val in list(defender.stages.items()):
                if val > 0:
                    defender.stages[stat] = 0
                    cleared = True
            if cleared:
                self.log(f"🌀 **{defender.name}**'s positive stat boosts were erased!")

        if move.self_stages and not attacker.fainted:
            self._apply_stage_list(attacker, move.self_stages)

        if not defender.fainted:
            if move.target_stages and self.rng.random() < move.target_stage_chance:
                self._apply_stage_list(defender, move.target_stages)
            if move.status and self.rng.random() < move.status_chance:
                self.apply_status(defender, move.status, source_label=move.name)
            if move.flinch_chance > 0 and not defender.acted_this_turn and self.rng.random() < move.flinch_chance:
                defender.flinched = True

        abilities.on_after_hit(self, attacker, defender, move)

        if move.recoil_pct > 0 and dealt > 0 and not attacker.fainted:
            recoil = max(1, int(round(dealt * move.recoil_pct)))
            self._deal_damage(attacker, recoil)
            self.log(f"💢 **{attacker.name}** took **{recoil} recoil damage**!")

        if move.pivot and not attacker.fainted and attacker_side.bench_alive_indices():
            bench = attacker_side.bench_alive_indices()
            target_idx = action.switch_idx if action.switch_idx in bench else max(
                bench, key=lambda idx: attacker_side.team[idx].hp / attacker_side.team[idx].max_hp
            )
            self._switch_unit(1 if attacker_side is self.side1 else 2, target_idx)

    def _execute_move_action(
        self,
        side_num: int,
        action: BattleAction,
        opp_action: BattleAction,
    ) -> None:
        attacker_side = self.side(side_num)
        defender_side = self.side(self.opponent_num(side_num))
        attacker = attacker_side.active
        defender = defender_side.active
        if attacker.fainted:
            return

        if not self._can_act_with_status(attacker):
            attacker.protect_streak = 0
            attacker.charging_move_key = None
            attacker.locked_move_key = None
            attacker.lock_turns_remaining = 0
            return

        slot = self._resolve_move_slot(attacker, action)
        if slot is None:
            self.log(f"😵 **{attacker.name}** has no PP left!")
            return
        move = slot.move

        if not move.protect:
            attacker.protect_streak = 0

        # Two-turn charge moves (Solar Beam)
        if move.requires_charge and attacker.charging_move_key != move.key:
            slot.pp = max(0, slot.pp - 1)
            attacker.charging_move_key = move.key
            attacker.acted_this_turn = True
            self.log(f"☀️ **{attacker.name}** is charging **{move.name}**!")
            return
        if attacker.charging_move_key == move.key:
            attacker.charging_move_key = None
        else:
            slot.pp = max(0, slot.pp - 1)

        # Multi-turn lock moves (Outrage)
        if move.lock_turns > 1:
            if attacker.locked_move_key == move.key and attacker.lock_turns_remaining > 0:
                attacker.lock_turns_remaining -= 1
                if attacker.lock_turns_remaining == 0:
                    attacker.locked_move_key = None
            elif attacker.locked_move_key is None:
                attacker.locked_move_key = move.key
                attacker.lock_turns_remaining = move.lock_turns - 1

        attacker.acted_this_turn = True

        # Sucker Punch requires foe to still be preparing an attacking move
        if move.sucker_punch:
            opp_slot = self._resolve_move_slot(defender, opp_action) if opp_action.kind == "move" else None
            if (
                defender.acted_this_turn
                or opp_action.kind != "move"
                or opp_slot is None
                or opp_slot.move.category == "status"
            ):
                self.log(f"❌ **{attacker.name}**'s **Sucker Punch** failed!")
                return

        if move.accuracy is not None and self.rng.uniform(0.0, 100.0) > float(move.accuracy):
            self.log(f"💨 **{attacker.name}** used **{move.name}**, but it missed!")
            return

        if move.category == "status":
            self._execute_status_move(attacker, defender, attacker_side, defender_side, move)
        else:
            self._execute_attack_move(attacker, defender, attacker_side, defender_side, move, action)

    def _end_of_turn(self) -> None:
        for side_num in (1, 2):
            side = self.side(side_num)
            unit = side.active
            if not unit.fainted:
                if unit.status == "burn":
                    dmg = max(1, unit.max_hp // 16)
                    self.log(f"🔥 **{unit.name}** took **{dmg}** burn damage!")
                    self._deal_damage(unit, dmg)
                elif unit.status == "poison":
                    dmg = max(1, unit.max_hp // 8)
                    self.log(f"☠️ **{unit.name}** took **{dmg}** poison damage!")
                    self._deal_damage(unit, dmg)

            if side.reflect_turns > 0:
                side.reflect_turns -= 1
                if side.reflect_turns == 0:
                    self.log(f"🧱 **{side.display_name}**'s Reflect wore off.")
            if side.light_screen_turns > 0:
                side.light_screen_turns -= 1
                if side.light_screen_turns == 0:
                    self.log(f"🔮 **{side.display_name}**'s Light Screen wore off.")
            if side.tailwind_turns > 0:
                side.tailwind_turns -= 1
                if side.tailwind_turns == 0:
                    self.log(f"🌬️ **{side.display_name}**'s Tailwind petered out.")

    def _handle_fainted_actives(self) -> None:
        self.pending_switch_sides = []
        for side_num in (1, 2):
            side = self.side(side_num)
            if side.active.fainted and side.bench_alive_indices():
                if side.is_ai:
                    best = choose_best_switch(self, side_num)
                    if best is not None:
                        self._switch_unit(side_num, best, forced=True)
                else:
                    self.pending_switch_sides.append(side_num)

    def resolve_turn(self, action1: BattleAction, action2: BattleAction) -> list[str]:
        """Resolve one full turn given both sides' submitted actions."""
        if self.is_over:
            return []

        self.turn += 1
        self.turn_log = [f"**— Turn {self.turn} —**"]

        for side in (self.side1, self.side2):
            side.active.protected = False
            side.active.protect_heal_if_hit = 0.0
            side.active.flinched = False
            side.active.acted_this_turn = False

        if action1.kind == "forfeit":
            self.log(f"🏳️ **{self.side1.display_name}** forfeited the battle!")
            self.winner = 2
            return list(self.turn_log)
        if action2.kind == "forfeit":
            self.log(f"🏳️ **{self.side2.display_name}** forfeited the battle!")
            self.winner = 1
            return list(self.turn_log)

        order = sorted(
            [(1, action1, action2), (2, action2, action1)],
            key=lambda item: self._resolve_action_priority(item[0], item[1]),
            reverse=True,
        )

        for side_num, act, opp_act in order:
            if act.kind == "switch":
                self._switch_unit(side_num, act.index, forced=False)
            elif act.kind == "move":
                self._execute_move_action(side_num, act, opp_act)
            self._check_battle_end()
            if self.is_over:
                break

        if not self.is_over:
            self._end_of_turn()
            self._check_battle_end()

        if not self.is_over:
            self._handle_fainted_actives()

        self.side1.selected_action = None
        self.side2.selected_action = None
        return list(self.turn_log)


def choose_best_switch(battle: BitBeastBattle, side_num: int) -> Optional[int]:
    """Pick the best surviving bench unit based on type matchup and remaining HP."""
    side = battle.side(side_num)
    foe = battle.side(battle.opponent_num(side_num)).active
    bench = side.bench_alive_indices()
    if not bench:
        return None

    def score_idx(idx: int) -> float:
        unit = side.team[idx]
        hp_frac = unit.hp / max(1, unit.max_hp)
        off_best = max(
            (effectiveness(slot.move.move_type, foe.types) for slot in unit.moves if slot.move.power > 0),
            default=1.0,
        )
        foe_best = max(
            (effectiveness(ft, unit.types) for ft in foe.types),
            default=1.0,
        )
        return hp_frac * 2.0 + off_best - foe_best * 0.7

    return max(bench, key=score_idx)


def choose_ai_action(battle: BitBeastBattle, side_num: int) -> BattleAction:
    """Select an intelligent action for an AI trainer or timed-out player."""
    side = battle.side(side_num)
    opp_side = battle.side(battle.opponent_num(side_num))
    attacker = side.active
    defender = opp_side.active

    if attacker.charging_move_key or attacker.locked_move_key:
        avail = battle.available_move_indices(side_num)
        return BattleAction(kind="move", index=avail[0] if avail else 0)

    best_idx = 0
    best_score = -1e9
    for idx in battle.available_move_indices(side_num):
        mv = attacker.moves[idx].move
        if mv.category == "status":
            score = _score_status_move(attacker, defender, side, mv)
        else:
            mult = effectiveness(mv.move_type, defender.types)
            stab = 1.5 if mv.move_type in attacker.types else 1.0
            stat_ratio = (
                attacker.effective_stat("atk" if mv.category == "physical" else "spa")
                / max(1, defender.effective_stat("def" if mv.category == "physical" else "spd"))
            )
            acc = (mv.accuracy or 100) / 100.0
            score = mv.power * stab * mult * stat_ratio * acc
            if mv.priority > 0 and defender.hp <= max(1, int(defender.max_hp * 0.30)):
                score *= 1.35
        score += battle.rng.uniform(0.0, 5.0)
        if score > best_score:
            best_score = score
            best_idx = idx
    return BattleAction(kind="move", index=best_idx)


def _score_status_move(
    attacker: BattleUnit,
    defender: BattleUnit,
    side: SideState,
    mv: Move,
) -> float:
    hp_ratio = attacker.hp / max(1, attacker.max_hp)
    if mv.heal_pct > 0:
        return 115.0 if hp_ratio < 0.45 else 5.0
    if mv.status and defender.status is None:
        if any(t in STATUS_IMMUNITIES.get(mv.status, set()) for t in defender.types):
            return 0.0
        return 75.0
    if mv.set_tailwind and side.tailwind_turns == 0:
        return 70.0
    if mv.self_stages and hp_ratio > 0.60:
        capped = all(attacker.stages.get(s, 0) >= 3 for s, _ in mv.self_stages)
        return 10.0 if capped else 80.0
    if mv.protect:
        return 20.0 if attacker.protect_streak == 0 and hp_ratio < 0.5 else 2.0
    return 10.0
