"""
tala.py — ❄️ Tala (Wolborg)  (IQ 5 Nightmare · 1v1 Solo-Only Boss)

Tala fights strictly 1v1 in the normal boss battle system at AI difficulty
``nightmare`` (IQ 5). When defeated, he awards:
  • 1× Winter Box (``xmas_2026.presents``)
  • 1× Winter Coupon (``xmas_2026.winter_coupons``)
  • Coins & Casino chips
"""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from typing import Optional

from .boss_abilities import BaseBossState

try:
    from utils.hp_system import HP_PER_STAT as _HP_PER_STAT
except Exception:  # pragma: no cover - fallback for isolated module loads
    _HP_PER_STAT = 15

_REPO_ROOT = Path(__file__).resolve().parents[3]
TALA_BEY_FILE = _REPO_ROOT / "beys" / "wolborg_silver.json"
TALA_AVATAR_FILE = _REPO_ROOT / "avatars" / "tala.json"
TALA_BIT_BEAST_FILE = _REPO_ROOT / "avatars" / "wolborg.json"

# Fallback values mirror current JSON data (135 * 15, 100 * 15, 110 * 15)
_DEFAULT_HP_BREAKDOWN = {
    "bey_hp": 135 * _HP_PER_STAT,        # 2025
    "avatar_hp": 100 * _HP_PER_STAT,     # 1500
    "bit_beast_hp": 110 * _HP_PER_STAT,  # 1650
}


def compute_tala_hp_breakdown() -> dict[str, int]:
    """Return Tala's HP components: Wolborg Bey + Tala Avatar + Wolborg Bit Beast."""
    bey_hp = _DEFAULT_HP_BREAKDOWN["bey_hp"]
    avatar_hp = _DEFAULT_HP_BREAKDOWN["avatar_hp"]
    bit_beast_hp = _DEFAULT_HP_BREAKDOWN["bit_beast_hp"]

    try:
        bey_data = json.loads(TALA_BEY_FILE.read_text(encoding="utf-8"))
        bey_stat = int((bey_data.get("stats") or {}).get("hp") or 0)
        if bey_stat > 0:
            bey_hp = bey_stat * _HP_PER_STAT
    except Exception:
        pass

    try:
        av_data = json.loads(TALA_AVATAR_FILE.read_text(encoding="utf-8"))
        av_bon = av_data.get("bonuses") or {}
        av_flat = float(av_bon.get("hp_flat") or 0)
        av_pct = max(0.0, float(av_bon.get("hp_percent") or 0))
        avatar_hp = int(round(av_flat * _HP_PER_STAT + bey_hp * av_pct))
    except Exception:
        pass

    try:
        bb_data = json.loads(TALA_BIT_BEAST_FILE.read_text(encoding="utf-8"))
        bb_bon = bb_data.get("bonuses") or {}
        bb_flat = float(bb_bon.get("hp_flat") or 0)
        bb_pct = max(0.0, float(bb_bon.get("hp_percent") or 0))
        bit_beast_hp = int(round(bb_flat * _HP_PER_STAT + bey_hp * bb_pct))
    except Exception:
        pass

    return {
        "bey_hp": bey_hp,
        "avatar_hp": avatar_hp,
        "bit_beast_hp": bit_beast_hp,
        "total_hp": bey_hp + avatar_hp + bit_beast_hp,
    }


def compute_tala_total_hp() -> int:
    """Return total boss HP for Tala (Wolborg Bey + Tala Avatar + Wolborg Bit Beast)."""
    return compute_tala_hp_breakdown()["total_hp"]


_TALA_HP_BREAKDOWN = compute_tala_hp_breakdown()

TALA_IMAGE_URL = (
    "https://cdn.discordapp.com/attachments/1520321120123748432/"
    "1585383241060454591/IMG_d767e7f3-79f7-4bbc-acfb-351334dda4a4.jpg"
    "?ex=6b2d76b3&is=6b2c2533&hm=c10f9fd8c4e046c40d5556a3c3c195aaa74d8ff36413ebee4d6d706dce07d46a&"
)

# ── Ability tuning ────────────────────────────────────────────────────────────
PERMAFROST_MAX = 4
PERMAFROST_DEF_PER = 10
PERMAFROST_ATK_PER = 8
TRUE_FROST_REFLECT_PCT = 0.18
CHILLED_ATK_PENALTY = 0.20
CHILLED_TURNS = 2
FROZEN_LOCK_TURNS = 1

TALA = {
    "name": "Tala (Wolborg)",
    "emoji": "❄️",
    "difficulty": "grandmaster",
    "ai_difficulty": "grandmaster",  # IQ 6 — overrides global BOSS_AI_DIFFICULTY
    "solo_only": True,               # Strictly 1v1 only
    "bey_id": "wolborg_silver",
    "avatar_id": "avatar_og_tala",
    "bit_beast_id": "avatar_bb_wolborg",
    "persona": (
        "cold, disciplined captain of the Blitzkrieg Boys; speaks in clipped "
        "tactical observations about spin, permafrost, and inevitable defeat"
    ),
    "hp": _TALA_HP_BREAKDOWN["total_hp"],
    "hp_breakdown": _TALA_HP_BREAKDOWN,
    "attack": 118,
    "defense": 110,
    "stamina": 142,
    "colour": 0x4ECBFF,
    "image_url": TALA_IMAGE_URL,
    "reward": {
        "coins": 50_000,
        "casino": 500,
        "winter_boxes": 1,
        "winter_coupons": 1,
        "title": "Winter Champion",
    },
    "blurb": (
        "1v1 ONLY · IQ 6 (Grandmaster). Tala wields **Wolborg** with both the "
        "**Tala Avatar** and **Wolborg Bit Beast** skill kits. "
        "Defeat him for **1× Winter Box** & **1× Winter Coupon**."
    ),
}

ENERGY_PER_TURN = 15
ENERGY_MAX = 100
FROST_MARK_MAX = 3


@dataclass
class TalaState(BaseBossState):
    """Deep-copyable state for Tala (Wolborg) AI lookahead cloning."""

    permafrost_stacks: int = 0
    awakened: bool = False
    chilled_turns: int = 0
    frozen_lock_turns: int = 0
    ultimate_used: bool = False
    round_no: int = 0
    blader_energy: int = 0
    bit_beast_energy: int = 0
    frost_marks: int = 0
    glacial_shield: int = 0
    glacial_shield_turns: int = 0
    cryo_reduction_turns: int = 0
    def_buff_turns: int = 0

    def copy(self) -> "TalaState":
        return TalaState(
            permafrost_stacks=self.permafrost_stacks,
            awakened=self.awakened,
            chilled_turns=self.chilled_turns,
            frozen_lock_turns=self.frozen_lock_turns,
            ultimate_used=self.ultimate_used,
            round_no=self.round_no,
            blader_energy=self.blader_energy,
            bit_beast_energy=self.bit_beast_energy,
            frost_marks=self.frost_marks,
            glacial_shield=self.glacial_shield,
            glacial_shield_turns=self.glacial_shield_turns,
            cryo_reduction_turns=self.cryo_reduction_turns,
            def_buff_turns=self.def_buff_turns,
        )

    def attack_bonus(self) -> float:
        return self.permafrost_stacks * PERMAFROST_ATK_PER

    def defense_bonus(self) -> float:
        return self.permafrost_stacks * PERMAFROST_DEF_PER

    def add_stack(self) -> bool:
        if self.permafrost_stacks >= PERMAFROST_MAX:
            return False
        self.permafrost_stacks += 1
        if self.permafrost_stacks == PERMAFROST_MAX:
            self.awakened = True
        return True

    def tick_energy(self) -> None:
        self.blader_energy = min(ENERGY_MAX, self.blader_energy + ENERGY_PER_TURN)
        self.bit_beast_energy = min(ENERGY_MAX, self.bit_beast_energy + ENERGY_PER_TURN)

    def choose_avatar_skill(self) -> Optional[str]:
        """Select highest-value affordable Tala Blader Avatar skill."""
        if self.blader_energy >= 100:
            return "Sub-Zero Command: Novae Rog"
        if self.blader_energy >= 50:
            return "Blitzkrieg Lockdown"
        if self.blader_energy >= 25:
            return "Cold Calculation"
        return None

    def choose_bit_beast_skill(self) -> Optional[str]:
        """Select highest-value affordable Wolborg Bit Beast skill."""
        if self.bit_beast_energy >= 100:
            return "Absolute Zero: Crystal Fang Tempest"
        if self.bit_beast_energy >= 50:
            return "Cryo-Gauntlet Counter"
        if self.bit_beast_energy >= 25:
            return "Glacial Crown Guard"
        return None

    def use_avatar_skill(self, skill_name: Optional[str] = None, *, boss_sta: float = 1.0, boss_hp: int = 1) -> Optional[dict]:
        """Spend Blader energy and return structured effect payload for Tala's avatar skill."""
        chosen = skill_name or self.choose_avatar_skill()
        if chosen == "Sub-Zero Command: Novae Rog" and self.blader_energy >= 100:
            self.blader_energy -= 100
            self.frozen_lock_turns = max(self.frozen_lock_turns, 1)
            heal = 200 if (boss_sta > 0 and boss_hp > 0) else 0
            return {
                "name": chosen, "source": "avatar_og_tala", "cost": 100,
                "damage": 820, "hits": 2, "second_hit_def_ignore": 0.35,
                "stamina_siphon_pct": 0.18, "heal_hp": heal,
                "frozen_lock_turns": 1, "frozen_lock_recoil_bonus": 0.20,
            }
        if chosen == "Blitzkrieg Lockdown" and self.blader_energy >= 50:
            self.blader_energy -= 50
            self.cryo_reduction_turns = max(self.cryo_reduction_turns, 1)
            self.chilled_turns = max(self.chilled_turns, 1)
            return {
                "name": chosen, "source": "avatar_og_tala", "cost": 50,
                "damage": 490, "damage_reduction": 0.35, "stamina_drain_pct": 0.12,
                "chilled_turns": 1, "chilled_atk_mod": -0.15,
            }
        if chosen == "Cold Calculation" and self.blader_energy >= 25:
            self.blader_energy -= 25
            self.def_buff_turns = max(self.def_buff_turns, 2)
            return {
                "name": chosen, "source": "avatar_og_tala", "cost": 25,
                "damage": 250, "def_buff_pct": 0.12, "def_buff_turns": 2,
                "energy_sap": 10,
            }
        return None

    def use_bit_beast_skill(self, skill_name: Optional[str] = None, *, boss_sta: float = 1.0, boss_hp: int = 1) -> Optional[dict]:
        """Spend Bit Beast energy and return structured effect payload for Wolborg's skill."""
        chosen = skill_name or self.choose_bit_beast_skill()
        if chosen == "Absolute Zero: Crystal Fang Tempest" and self.bit_beast_energy >= 100:
            self.bit_beast_energy -= 100
            consumed = min(FROST_MARK_MAX, self.frost_marks)
            self.frost_marks -= consumed
            self.frozen_lock_turns = max(self.frozen_lock_turns, 1)
            heal = 240 if (boss_sta > 0 and boss_hp > 0) else 0
            return {
                "name": chosen, "source": "avatar_bb_wolborg", "cost": 100,
                "damage": 760 + consumed * 60, "hits": 3, "final_hit_def_ignore": 0.30,
                "frost_marks_consumed": consumed, "stamina_siphon_pct": 0.15,
                "heal_hp": heal, "frozen_lock_turns": 1,
            }
        if chosen == "Cryo-Gauntlet Counter" and self.bit_beast_energy >= 50:
            self.bit_beast_energy -= 50
            self.cryo_reduction_turns = max(self.cryo_reduction_turns, 1)
            self.chilled_turns = max(self.chilled_turns, 1)
            return {
                "name": chosen, "source": "avatar_bb_wolborg", "cost": 50,
                "damage": 480 + self.frost_marks * 60, "damage_reduction": 0.35,
                "chilled_turns": 1, "chilled_atk_mod": -0.15,
            }
        if chosen == "Glacial Crown Guard" and self.bit_beast_energy >= 25:
            self.bit_beast_energy -= 25
            self.glacial_shield = 300
            self.glacial_shield_turns = 2
            self.frost_marks = min(FROST_MARK_MAX, self.frost_marks + 1)
            return {
                "name": chosen, "source": "avatar_bb_wolborg", "cost": 25,
                "shield": 300, "turns": 2, "counter_damage": 200,
                "frost_marks": self.frost_marks,
            }
        return None

    def status_lines(self) -> list[str]:
        parts = [
            f"❄️ Permafrost {self.permafrost_stacks}/{PERMAFROST_MAX}",
            f"🧊 Frost Marks {self.frost_marks}/{FROST_MARK_MAX}",
            f"👤 Tala {self.blader_energy}/100⚡",
            f"🐉 Wolborg {self.bit_beast_energy}/100⚡",
        ]
        if self.awakened:
            parts.append("💠 Awakened")
        if self.chilled_turns > 0:
            parts.append(f"🥶 Chilled ({self.chilled_turns}t)")
        if self.frozen_lock_turns > 0:
            parts.append(f"🧊 Frozen Lock ({self.frozen_lock_turns}t)")
        return parts

    def describe_ultimate(self) -> str:
        return (
            "Novae Rog: Absolute Zero Tempest + Tala Avatar (Sub-Zero Command) "
            "+ Wolborg Bit Beast (Crystal Fang Tempest)."
        )


def new_state() -> TalaState:
    return TalaState()


def opening_lines(cfg: Optional[dict] = None) -> list[str]:
    return [
        "❄️ **Tala (Wolborg)** enters the stadium — *1v1 only, IQ 6 Grandmaster AI!*",
        "👤 **Tala Avatar** & 🐉 **Wolborg Bit Beast** skills are active!",
    ]
