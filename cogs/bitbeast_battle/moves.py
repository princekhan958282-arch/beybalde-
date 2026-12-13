"""Unified move catalog for the standalone Pokémon-style Bit Beast battle engine."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class Move:
    key: str
    name: str
    move_type: str
    category: str                  # "physical" | "special" | "status"
    power: int = 0
    accuracy: Optional[int] = 100  # None = always hits / self-targeted
    pp: int = 10
    priority: int = 0
    crit_stage: int = 0
    contact: bool = False
    ignore_stages: bool = False
    break_screens: bool = False
    pivot: bool = False
    protect: bool = False
    sucker_punch: bool = False
    lock_turns: int = 0
    flinch_chance: float = 0.0
    recoil_pct: float = 0.0
    heal_pct: float = 0.0
    self_stages: tuple[tuple[str, int], ...] = ()
    target_stages: tuple[tuple[str, int], ...] = ()
    target_stage_chance: float = 1.0
    status: Optional[str] = None
    status_chance: float = 1.0
    set_screen: Optional[str] = None
    set_tailwind: bool = False
    reset_target_boosts: bool = False
    requires_charge: bool = False
    protect_heal_if_hit: float = 0.0
    description: str = ""


def _m(key: str, name: str, move_type: str, category: str, **kw) -> tuple[str, Move]:
    return key, Move(key=key, name=name, move_type=move_type, category=category, **kw)


MOVES: dict[str, Move] = dict([
    # ── Signature moves ───────────────────────────────────────────────────────
    _m("dragon_claw", "Dragon Claw", "Dragon", "physical",
       power=85, accuracy=100, pp=15, contact=True,
       description="Slashes the foe with sharp draconic claws."),
    _m("hyper_tornado", "Hyper Tornado", "Flying", "special",
       power=95, accuracy=95, pp=10, flinch_chance=0.20,
       description="Whips up a fierce gale; 20% chance to flinch."),
    _m("storm_surge", "Storm Surge", "Flying", "status",
       power=0, accuracy=None, pp=15,
       self_stages=(("atk", 1), ("spa", 1), ("spe", 1)),
       description="Raises Attack, Sp. Atk, and Speed by 1 stage."),
    _m("galaxy_storm", "Galaxy Storm", "Dragon", "special",
       power=120, accuracy=90, pp=5, ignore_stages=True,
       description="Dragon hurricane that ignores the target's defensive stat boosts."),

    _m("flame_saber", "Flame Saber", "Fire", "special",
       power=90, accuracy=100, pp=15, status="burn", status_chance=0.15,
       description="Scorching flame strike; 15% chance to Burn."),
    _m("hurricane_wing", "Hurricane Wing", "Flying", "special",
       power=100, accuracy=90, pp=10, flinch_chance=0.20,
       description="Blazing aerial tempest; 20% chance to flinch."),
    _m("dranzer_rebirth", "Dranzer Rebirth", "Fire", "status",
       power=0, accuracy=None, pp=5, heal_pct=0.50, set_screen="both",
       description="Restores 50% max HP and raises Reflect + Light Screen."),
    _m("plasma_saber", "Plasma Saber", "Fire", "special",
       power=120, accuracy=95, pp=5, self_stages=(("spd", 1),),
       status="burn", status_chance=0.20,
       description="Raises Sp. Def +1 stage; 20% chance to Burn."),

    _m("thunder_slash_claw", "Thunder Slash Claw", "Electric", "physical",
       power=95, accuracy=100, pp=15, contact=True,
       status="paralyze", status_chance=0.20,
       description="Electrified claw strike; 20% chance to Paralyze."),
    _m("frost_fang", "Frost Fang", "Ice", "physical",
       power=85, accuracy=95, pp=15, contact=True,
       flinch_chance=0.15, status="freeze", status_chance=0.15,
       description="Chilling bite; 15% Freeze and 15% flinch."),
    _m("vulcan_claw", "Vulcan Claw", "Fighting", "physical",
       power=90, accuracy=100, pp=10, contact=True,
       crit_stage=1, break_screens=True,
       description="High-crit strike that shatters Reflect and Light Screen."),
    _m("glacier_roar", "Glacier Roar", "Ice", "status",
       power=0, accuracy=None, pp=15,
       self_stages=(("atk", 2), ("spe", 1)),
       description="Raises Attack by 2 stages and Speed by 1 stage."),

    _m("wonder_attack", "Wonder Attack", "Steel", "physical",
       power=90, accuracy=100, pp=15, contact=True,
       target_stages=(("def", -1),), target_stage_chance=0.20,
       description="Relentless steel charge; 20% chance to lower Defense."),
    _m("valor_strike", "Valor Strike", "Fighting", "physical",
       power=100, accuracy=95, pp=10, contact=True, break_screens=True,
       description="Heroic blow that breaks Reflect and Light Screen."),
    _m("wonder_reboot", "Wonder Reboot", "Steel", "status",
       power=0, accuracy=None, pp=15,
       self_stages=(("atk", 1), ("spe", 2)),
       description="Raises Attack by 1 stage and Speed by 2 stages."),
    _m("valkyrie_winged_storm", "Valkyrie Winged Storm", "Fighting", "physical",
       power=120, accuracy=90, pp=5, contact=True,
       self_stages=(("def", -1), ("spd", -1)),
       description="All-out aerial assault; lowers user's Def and Sp. Def by 1."),

    _m("void_cataclysm", "Void Cataclysm", "Dark", "special",
       power=110, accuracy=95, pp=5, reset_target_boosts=True,
       description="Void shockwave that clears the target's positive stat boosts."),
    _m("shadow_blade", "Shadow Blade", "Steel", "physical",
       power=95, accuracy=100, pp=15, contact=True, crit_stage=1,
       description="Dark-forged sword strike with a high critical-hit ratio."),
    _m("void_aegis", "Void Aegis", "Steel", "status",
       power=0, accuracy=None, pp=10,
       self_stages=(("def", 1), ("spd", 1)),
       description="Raises Defense and Sp. Def by 1 stage."),
    _m("obsidian_barrier", "Obsidian Barrier", "Dark", "status",
       power=0, accuracy=None, pp=10, priority=4,
       protect=True, protect_heal_if_hit=0.25,
       description="Blocks incoming attacks this turn and heals 25% HP if struck."),

    # ── Shared Pokémon moves (10 per Bit Beast) ───────────────────────────────
    _m("draco_meteor", "Draco Meteor", "Dragon", "special",
       power=130, accuracy=90, pp=5, self_stages=(("spa", -2),),
       description="Summons comets; harshly lowers user's Sp. Atk by 2 stages."),
    _m("outrage", "Outrage", "Dragon", "physical",
       power=120, accuracy=100, pp=10, contact=True, lock_turns=2,
       description="Rampages for 2 turns with massive Dragon power."),
    _m("hurricane", "Hurricane", "Flying", "special",
       power=110, accuracy=75, pp=10, flinch_chance=0.20,
       description="Fierce wind blast; 20% chance to flinch."),
    _m("air_slash", "Air Slash", "Flying", "special",
       power=75, accuracy=95, pp=15, flinch_chance=0.30,
       description="Cuts with blades of air; 30% chance to flinch."),
    _m("dragon_dance", "Dragon Dance", "Dragon", "status",
       power=0, accuracy=None, pp=20, self_stages=(("atk", 1), ("spe", 1)),
       description="Mystic dance raising Attack and Speed by 1 stage."),
    _m("extreme_speed", "Extreme Speed", "Normal", "physical",
       power=80, accuracy=100, pp=5, priority=2, contact=True,
       description="Blindingly fast charge (+2 priority)."),
    _m("flamethrower", "Flamethrower", "Fire", "special",
       power=90, accuracy=100, pp=15, status="burn", status_chance=0.10,
       description="Scorching stream of fire; 10% chance to Burn."),
    _m("earthquake", "Earthquake", "Ground", "physical",
       power=100, accuracy=100, pp=10,
       description="Seismic shockwave with full 100 power."),
    _m("roost", "Roost", "Flying", "status",
       power=0, accuracy=None, pp=10, heal_pct=0.50,
       description="Lands and restores 50% of max HP."),
    _m("protect", "Protect", "Normal", "status",
       power=0, accuracy=None, pp=10, priority=4, protect=True,
       description="Evades enemy moves this turn (fails more often if repeated)."),

    _m("heat_wave", "Heat Wave", "Fire", "special",
       power=95, accuracy=90, pp=10, status="burn", status_chance=0.10,
       description="Exhales scorching wind; 10% chance to Burn."),
    _m("fire_blast", "Fire Blast", "Fire", "special",
       power=110, accuracy=85, pp=5, status="burn", status_chance=0.10,
       description="Intense inferno; 10% chance to Burn."),
    _m("will_o_wisp", "Will-O-Wisp", "Fire", "status",
       power=0, accuracy=85, pp=15, status="burn", status_chance=1.0,
       description="Inflicts Burn (halves foe's Physical damage)."),
    _m("solar_beam", "Solar Beam", "Grass", "special",
       power=120, accuracy=100, pp=10, requires_charge=True,
       description="Absorbs light on turn 1, fires a 120-power beam on turn 2."),
    _m("calm_mind", "Calm Mind", "Psychic", "status",
       power=0, accuracy=None, pp=20, self_stages=(("spa", 1), ("spd", 1)),
       description="Focuses spirit to raise Sp. Atk and Sp. Def by 1 stage."),
    _m("tailwind", "Tailwind", "Flying", "status",
       power=0, accuracy=None, pp=15, set_tailwind=True,
       description="Doubles your team's Speed for 4 turns."),
    _m("u_turn", "U-turn", "Bug", "physical",
       power=70, accuracy=100, pp=20, contact=True, pivot=True,
       description="Strikes and switches to another Bit Beast on your team."),

    _m("wild_charge", "Wild Charge", "Electric", "physical",
       power=90, accuracy=100, pp=15, contact=True, recoil_pct=0.25,
       description="Reckless electric tackle; user takes 25% recoil damage."),
    _m("icicle_crash", "Icicle Crash", "Ice", "physical",
       power=85, accuracy=90, pp=10, flinch_chance=0.30,
       description="Drops jagged icicles; 30% chance to flinch."),
    _m("ice_shard", "Ice Shard", "Ice", "physical",
       power=40, accuracy=100, pp=30, priority=1,
       description="Hurls flash-frozen ice (+1 priority)."),
    _m("close_combat", "Close Combat", "Fighting", "physical",
       power=120, accuracy=100, pp=5, contact=True,
       self_stages=(("def", -1), ("spd", -1)),
       description="Reckless 120-power barrage; lowers Def and Sp. Def by 1."),
    _m("crunch", "Crunch", "Dark", "physical",
       power=80, accuracy=100, pp=15, contact=True,
       target_stages=(("def", -1),), target_stage_chance=0.20,
       description="Bites down hard; 20% chance to lower Defense."),
    _m("iron_tail", "Iron Tail", "Steel", "physical",
       power=100, accuracy=75, pp=15, contact=True,
       target_stages=(("def", -1),), target_stage_chance=0.30,
       description="Slams with a hardened tail; 30% chance to lower Defense."),
    _m("swords_dance", "Swords Dance", "Normal", "status",
       power=0, accuracy=None, pp=20, self_stages=(("atk", 2),),
       description="Sharply raises Attack by 2 stages."),
    _m("thunder_wave", "Thunder Wave", "Electric", "status",
       power=0, accuracy=90, pp=20, status="paralyze", status_chance=1.0,
       description="Weak electric jolt that Paralyzes the target."),
    _m("bulk_up", "Bulk Up", "Fighting", "status",
       power=0, accuracy=None, pp=20, self_stages=(("atk", 1), ("def", 1)),
       description="Tenses muscles to raise Attack and Defense by 1 stage."),

    _m("bullet_punch", "Bullet Punch", "Steel", "physical",
       power=40, accuracy=100, pp=30, priority=1, contact=True,
       description="Mach-speed steel jab (+1 priority)."),
    _m("iron_head", "Iron Head", "Steel", "physical",
       power=80, accuracy=100, pp=15, contact=True, flinch_chance=0.30,
       description="Headbutt with iron force; 30% chance to flinch."),
    _m("aura_sphere", "Aura Sphere", "Fighting", "special",
       power=80, accuracy=None, pp=20,
       description="Fires a pulse of pure aura that never misses."),
    _m("brave_bird", "Brave Bird", "Flying", "physical",
       power=120, accuracy=100, pp=15, contact=True, recoil_pct=0.33,
       description="Dives from the sky; user takes 33% recoil damage."),
    _m("agility", "Agility", "Psychic", "status",
       power=0, accuracy=None, pp=30, self_stages=(("spe", 2),),
       description="Relaxes body to sharply raise Speed by 2 stages."),
    _m("zen_headbutt", "Zen Headbutt", "Psychic", "physical",
       power=80, accuracy=90, pp=15, contact=True, flinch_chance=0.20,
       description="Focused psychic strike; 20% chance to flinch."),

    _m("dark_pulse", "Dark Pulse", "Dark", "special",
       power=80, accuracy=100, pp=15, flinch_chance=0.20,
       description="Releases a dark aura; 20% chance to flinch."),
    _m("sucker_punch", "Sucker Punch", "Dark", "physical",
       power=70, accuracy=100, pp=5, priority=1, contact=True, sucker_punch=True,
       description="Strikes first (+1 priority); fails unless foe uses an attack."),
    _m("flash_cannon", "Flash Cannon", "Steel", "special",
       power=80, accuracy=100, pp=10,
       target_stages=(("spd", -1),), target_stage_chance=0.10,
       description="Gathers light energy; 10% chance to lower Sp. Def."),
    _m("nasty_plot", "Nasty Plot", "Dark", "status",
       power=0, accuracy=None, pp=20, self_stages=(("spa", 2),),
       description="Sharply raises Sp. Atk by 2 stages."),
    _m("toxic", "Toxic", "Poison", "status",
       power=0, accuracy=90, pp=10, status="poison", status_chance=1.0,
       description="Inflicts Poison (deals 1/8 max HP damage each turn)."),
    _m("recover", "Recover", "Normal", "status",
       power=0, accuracy=None, pp=10, heal_pct=0.50,
       description="Restores 50% of max HP."),
])


def get_move(key_or_name: str) -> Optional[Move]:
    q = str(key_or_name or "").strip().lower()
    if not q:
        return None
    if q in MOVES:
        return MOVES[q]
    for move in MOVES.values():
        if move.name.lower() == q:
            return move
    return None
