"""Dedicated Bit Beast Abilities Engine (completely independent of cogs/abilities/)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .engine import BattleUnit, BitBeastBattle
    from .moves import Move


@dataclass(frozen=True, slots=True)
class AbilityDef:
    """Metadata for a Bit Beast's signature ability."""

    key: str
    name: str
    summary: str


ABILITY_DEFS: dict[str, AbilityDef] = {
    "storm_sovereign": AbilityDef(
        key="storm_sovereign",
        name="Storm Sovereign",
        summary="+20% power on Dragon & Flying moves; +1 Speed stage on KO.",
    ),
    "crimson_rebirth": AbilityDef(
        key="crimson_rebirth",
        name="Crimson Rebirth",
        summary="Once per battle, survives a KO blow at 30% Max HP and cures status.",
    ),
    "static_fang": AbilityDef(
        key="static_fang",
        name="Static Fang",
        summary="+1 crit stage and 15% Paralyze chance on Physical hits.",
    ),
    "victory_reboot": AbilityDef(
        key="victory_reboot",
        name="Victory Reboot",
        summary="Below 50% HP: gains +1 Speed stage (once per entry) and +25% STAB power.",
    ),
    "void_armor": AbilityDef(
        key="void_armor",
        name="Void Armor",
        summary="Immune to critical hits and takes 20% less super-effective damage.",
    ),
}


def get_ability(key: str) -> AbilityDef:
    """Return the AbilityDef for a key (or a safe fallback)."""
    return ABILITY_DEFS.get(
        key,
        AbilityDef(key=key, name=key.replace("_", " ").title(), summary=""),
    )


def _is_low_hp(unit: "BattleUnit") -> bool:
    return 0 < unit.hp * 2 < unit.max_hp


def _maybe_trigger_victory_reboot(
    battle: "BitBeastBattle",
    unit: "BattleUnit",
) -> None:
    if unit.ability_key != "victory_reboot" or unit.fainted:
        return
    if unit.ability_used or not _is_low_hp(unit):
        return
    unit.ability_used = True
    delta = unit.change_stage("spe", 1)
    if delta > 0:
        battle.log(f"⚡ **{unit.name}**'s **Victory Reboot** kicked in! Speed rose (+1)!")
    else:
        battle.log(f"⚡ **{unit.name}**'s **Victory Reboot** surged (Speed already maxed)!")


def on_switch_in(battle: "BitBeastBattle", unit: "BattleUnit") -> None:
    """Trigger switch-in ability effects."""
    # Victory Reboot resets per entry so switching back in at <50% HP refreshes the boost.
    if unit.ability_key == "victory_reboot":
        unit.ability_used = False
        _maybe_trigger_victory_reboot(battle, unit)


def modify_attack_power(
    attacker: "BattleUnit",
    move: "Move",
    power: float,
) -> float:
    """Adjust base move power based on the attacker's ability."""
    if attacker.ability_key == "storm_sovereign" and move.move_type in {"Dragon", "Flying"}:
        return power * 1.20
    if (
        attacker.ability_key == "victory_reboot"
        and _is_low_hp(attacker)
        and move.move_type in attacker.types
    ):
        return power * 1.25
    return power


def modify_crit_stage(
    attacker: "BattleUnit",
    move: "Move",
    stage: int,
) -> int:
    """Adjust critical hit stage based on the attacker's ability."""
    if attacker.ability_key == "static_fang" and move.category == "physical":
        return stage + 1
    return stage


def allow_crit(defender: "BattleUnit") -> bool:
    """Return False if the defender's ability blocks critical hits."""
    return defender.ability_key != "void_armor"


def modify_incoming_damage(
    battle: "BitBeastBattle",
    defender: "BattleUnit",
    effectiveness_mult: float,
    damage: int,
) -> int:
    """Adjust incoming damage after type calculation."""
    if defender.ability_key == "void_armor" and effectiveness_mult > 1.0 and damage > 0:
        reduced = max(1, int(damage * 0.80))
        battle.log(f"🛡️ **{defender.name}**'s **Void Armor** softened the super-effective hit!")
        return reduced
    return damage


def on_damage_taken(battle: "BitBeastBattle", unit: "BattleUnit") -> None:
    """Trigger HP-threshold abilities after a unit survives damage."""
    _maybe_trigger_victory_reboot(battle, unit)


def on_after_hit(
    battle: "BitBeastBattle",
    attacker: "BattleUnit",
    defender: "BattleUnit",
    move: "Move",
) -> None:
    """Run post-hit ability effects for both attacker and defender."""
    if (
        attacker.ability_key == "static_fang"
        and move.category == "physical"
        and not defender.fainted
        and defender.status is None
        and battle.rng.random() < 0.15
    ):
        battle.apply_status(
            defender,
            "paralyze",
            source_label=f"{attacker.name}'s **Static Fang**",
        )
    if not defender.fainted:
        on_damage_taken(battle, defender)


def on_lethal_damage(battle: "BitBeastBattle", unit: "BattleUnit") -> bool:
    """Check if an ability prevents a KO. Returns True if the unit survived."""
    if unit.ability_key != "crimson_rebirth" or unit.ability_used:
        return False
    unit.ability_used = True
    revive_hp = max(1, int(round(unit.max_hp * 0.30)))
    unit.hp = revive_hp
    cured = unit.status
    unit.status = None
    unit.lock_turns_remaining = 0
    unit.locked_move_key = None
    cure_note = f" and cured its **{cured}**" if cured else ""
    battle.log(
        f"🔥 **{unit.name}** triggered **Crimson Rebirth**, rising at **{revive_hp}/{unit.max_hp} HP**{cure_note}!"
    )
    return True


def on_ko(battle: "BitBeastBattle", attacker: "BattleUnit", defender: "BattleUnit") -> None:
    """Trigger ability effects when `attacker` knocks out `defender`."""
    if attacker.ability_key == "storm_sovereign" and not attacker.fainted:
        delta = attacker.change_stage("spe", 1)
        if delta > 0:
            battle.log(
                f"🌪️ **{attacker.name}**'s **Storm Sovereign** roared after KO'ing {defender.name}! Speed rose (+1)!"
            )
