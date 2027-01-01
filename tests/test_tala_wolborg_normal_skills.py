"""Regression tests for Tala/Wolborg signature skills on BattleSkillManager."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from cogs.battle.battle_skills import BattleSkillManager, PlayerSkillState

ROOT = Path(__file__).resolve().parents[1]


class FakeStamina:
    def __init__(self):
        self.stamina = {"npc": 80.0, "player": 80.0}
        self.gauge = {"npc": 0, "player": 0}

    def cap_for(self, key):
        return 100.0


def make_manager():
    wolborg = json.loads((ROOT / "beys" / "wolborg_silver.json").read_text(encoding="utf-8"))
    session = SimpleNamespace(
        round=1,
        finished=False,
        avatars_enabled=True,
        hp={"npc": 2000, "player": 2000},
        max_hp=2000,
        max_hp_per_player={"npc": 2000, "player": 2000},
        blades={"npc": wolborg, "player": {"id": "test", "name": "Target", "stats": {"defense": 100}}},
        avatar_cards={"npc": json.loads((ROOT / "avatars" / "tala.json").read_text(encoding="utf-8")), "player": {}},
        bit_beast_cards={"npc": json.loads((ROOT / "avatars" / "wolborg.json").read_text(encoding="utf-8")), "player": {}},
        stamina_manager=FakeStamina(),
        stability_manager=SimpleNamespace(_apply=lambda *args, **kwargs: []),
        status=SimpleNamespace(active_buffs={"npc": [], "player": []}),
        moves={"npc": "attack", "player": "attack"},
        players=[],
        npc_controller=None,
    )
    from cogs.battle.status_manager import StatusManager
    session.status = StatusManager(session)
    manager = BattleSkillManager(session, states={"npc": PlayerSkillState(), "player": PlayerSkillState()})
    # Keep healing observable without coupling these tests to HP scaling.
    manager.heal = lambda key, amount, logs, label: logs.append(f"{label} healed {amount}")
    return session, manager


def test_tala_avatar_signature_skills_execute_in_normal_skill_manager():
    session, manager = make_manager()
    logs = []
    tala = session.avatar_cards["npc"]["skills"]

    manager._apply_blader_skill_effect("npc", "player", {"raw": tala[0]}, logs)
    assert session.hp["player"] == 1750
    assert manager.effect("npc", "guard_def_pct")["pct"] == 0.12
    assert manager._state_for("player").blader_energy == 90

    manager._apply_blader_skill_effect("npc", "player", {"raw": tala[1]}, logs)
    assert session.hp["player"] == 1260
    assert manager.effect("npc", "tactical_mitigate")["pct"] == 0.35
    assert session.stamina_manager.stamina["player"] < 80
    assert manager.effect("player", "signature_chill")["pct"] == -0.15
    assert manager.stat_multiplier("player", "attack") == 0.85

    manager._apply_blader_skill_effect("npc", "player", {"raw": tala[2]}, logs)
    assert session.hp["player"] < 500
    assert any("Sub-Zero Command" in line for line in logs)


def test_wolborg_bit_beast_signature_skills_execute_and_track_frost_marks():
    session, manager = make_manager()
    logs = []
    skills = session.bit_beast_cards["npc"]["skills"]

    manager._apply_bit_beast_skill_effect("npc", "player", {"raw": skills[0]}, logs)
    assert manager.effect("npc", "shield")["hp"] == 300
    assert manager.effect("npc", "glacial_crown_counter")["damage"] == 200
    assert manager.effect("npc", "wolborg_frost_marks")["marks"] == 1

    manager._apply_bit_beast_skill_effect("npc", "player", {"raw": skills[1]}, logs)
    assert manager.effect("npc", "bb_mitigate")["pct"] == 0.35
    assert manager.effect("npc", "cryo_gauntlet_counter")["damage"] == 480

    # The ultimate consumes the marks built by the first skill.
    manager._apply_bit_beast_skill_effect("npc", "player", {"raw": skills[2]}, logs)
    assert session.hp["player"] < 1200
    assert manager.effect("npc", "wolborg_frost_marks")["marks"] == 0
    assert any("Frost Marks consumed" in line for line in logs)
