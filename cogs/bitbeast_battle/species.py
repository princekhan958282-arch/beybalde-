"""Bit Beast species registry: stats, Pokémon dual types, abilities, and 14-move learnsets."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from .moves import MOVES


@dataclass(frozen=True)
class BitBeastSpecies:
    avatar_id: str
    name: str
    types: tuple[str, str]
    hp: int
    atk: int
    def_: int
    spa: int
    spd: int
    spe: int
    ability_key: str
    default_moves: tuple[str, str, str, str]
    learnset: tuple[str, ...]

    @property
    def bst(self) -> int:
        return self.hp + self.atk + self.def_ + self.spa + self.spd + self.spe


SPECIES: dict[str, BitBeastSpecies] = {
    "avatar_bb_dragoon": BitBeastSpecies(
        avatar_id="avatar_bb_dragoon",
        name="Dragoon",
        types=("Dragon", "Flying"),
        hp=80,
        atk=160,
        def_=70,
        spa=180,
        spd=55,
        spe=98,
        ability_key="storm_sovereign",
        default_moves=("dragon_claw", "hyper_tornado", "storm_surge", "galaxy_storm"),
        learnset=(
            "dragon_claw", "hyper_tornado", "storm_surge", "galaxy_storm",
            "draco_meteor", "outrage", "hurricane", "air_slash", "dragon_dance",
            "extreme_speed", "flamethrower", "earthquake", "roost", "protect",
        ),
    ),
    "avatar_bb_dranzer": BitBeastSpecies(
        avatar_id="avatar_bb_dranzer",
        name="Dranzer",
        types=("Fire", "Flying"),
        hp=105,
        atk=105,
        def_=99,
        spa=155,
        spd=99,
        spe=80,
        ability_key="crimson_rebirth",
        default_moves=("flame_saber", "hurricane_wing", "dranzer_rebirth", "plasma_saber"),
        learnset=(
            "flame_saber", "hurricane_wing", "dranzer_rebirth", "plasma_saber",
            "heat_wave", "fire_blast", "air_slash", "roost", "will_o_wisp",
            "solar_beam", "calm_mind", "tailwind", "u_turn", "protect",
        ),
    ),
    "avatar_bb_driger": BitBeastSpecies(
        avatar_id="avatar_bb_driger",
        name="Driger",
        types=("Electric", "Ice"),
        hp=85,
        atk=170,
        def_=130,
        spa=80,
        spd=89,
        spe=89,
        ability_key="static_fang",
        default_moves=("thunder_slash_claw", "frost_fang", "vulcan_claw", "glacier_roar"),
        learnset=(
            "thunder_slash_claw", "frost_fang", "vulcan_claw", "glacier_roar",
            "wild_charge", "icicle_crash", "ice_shard", "close_combat", "crunch",
            "iron_tail", "swords_dance", "thunder_wave", "bulk_up", "protect",
        ),
    ),
    "avatar_bb_wonder_valkyrie": BitBeastSpecies(
        avatar_id="avatar_bb_wonder_valkyrie",
        name="Wonder Valkyrie",
        types=("Steel", "Fighting"),
        hp=90,
        atk=140,
        def_=100,
        spa=70,
        spd=90,
        spe=120,
        ability_key="victory_reboot",
        default_moves=("wonder_attack", "valor_strike", "wonder_reboot", "valkyrie_winged_storm"),
        learnset=(
            "wonder_attack", "valor_strike", "wonder_reboot", "valkyrie_winged_storm",
            "bullet_punch", "iron_head", "close_combat", "aura_sphere", "brave_bird",
            "swords_dance", "agility", "u_turn", "zen_headbutt", "protect",
        ),
    ),
    "avatar_bb_omega_whisper": BitBeastSpecies(
        avatar_id="avatar_bb_omega_whisper",
        name="Omega Whisper",
        types=("Dark", "Steel"),
        hp=110,
        atk=110,
        def_=110,
        spa=110,
        spd=110,
        spe=110,
        ability_key="void_armor",
        default_moves=("void_cataclysm", "shadow_blade", "void_aegis", "obsidian_barrier"),
        learnset=(
            "void_cataclysm", "shadow_blade", "void_aegis", "obsidian_barrier",
            "dark_pulse", "sucker_punch", "flash_cannon", "iron_head", "nasty_plot",
            "swords_dance", "thunder_wave", "toxic", "recover", "protect",
        ),
    ),
}


def all_species() -> list[BitBeastSpecies]:
    return list(SPECIES.values())


def get_species(id_or_name: str) -> Optional[BitBeastSpecies]:
    q = str(id_or_name or "").strip().lower()
    if not q:
        return None
    if q in SPECIES:
        return SPECIES[q]
    exact = [s for s in SPECIES.values() if s.name.lower() == q]
    if exact:
        return exact[0]
    hits = [s for s in SPECIES.values() if q in s.name.lower()]
    return hits[0] if len(hits) == 1 else None


def compute_stats(species: BitBeastSpecies, *, level: int = 50, stars: int = 1) -> dict[str, int]:
    """Standard Pokémon stat formula using card Stars (1-15) mapped to IVs (3-31)."""
    lv = max(1, min(100, int(level or 50)))
    st = max(1, min(15, int(stars or 1)))
    iv = min(31, st * 2 + 1)
    hp = ((2 * species.hp + iv) * lv) // 100 + lv + 10
    return {
        "hp": hp,
        "atk": ((2 * species.atk + iv) * lv) // 100 + 5,
        "def": ((2 * species.def_ + iv) * lv) // 100 + 5,
        "spa": ((2 * species.spa + iv) * lv) // 100 + 5,
        "spd": ((2 * species.spd + iv) * lv) // 100 + 5,
        "spe": ((2 * species.spe + iv) * lv) // 100 + 5,
    }


def validate_species_catalog() -> None:
    """Assert every species has 14 valid unique moves and 4 valid defaults."""
    for sp in SPECIES.values():
        if len(sp.learnset) != 14 or len(set(sp.learnset)) != 14:
            raise ValueError(f"{sp.name}: learnset must have 14 unique moves")
        if len(sp.default_moves) != 4 or not set(sp.default_moves) <= set(sp.learnset):
            raise ValueError(f"{sp.name}: default_moves must be 4 moves inside learnset")
        for mkey in sp.learnset:
            if mkey not in MOVES:
                raise ValueError(f"{sp.name}: unknown move {mkey!r}")


validate_species_catalog()
