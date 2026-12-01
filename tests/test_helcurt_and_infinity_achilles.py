"""Unit tests for Helcurt Nightfall Arrival nerf and Infinity Achilles Infinity Attack fix."""
import copy
import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from cogs.abilities.ability_engine import AbilityEngine
from cogs.avatar.avatar_engine import AvatarBonuses
from cogs.battle.avatar_combat import apply_defence_break
from cogs.battle.status_manager import StatusManager
from cogs.core.constants import MOVE_ATTACK
from utils.character_registry import REGISTRY

ROOT = Path(__file__).resolve().parents[1]


class TestHelcurtNerf(unittest.TestCase):
    def setUp(self):
        self.helcurt = json.loads((ROOT / "avatars" / "helcurt.json").read_text(encoding="utf-8"))

    def test_nightfall_arrival_values_and_one_turn_duration(self):
        nightfall = next(s for s in self.helcurt["skills"] if s["name"] == "Nightfall Arrival")
        self.assertEqual(nightfall["bonuses"]["defence_break_min"], 0.3)
        self.assertEqual(nightfall["bonuses"]["defence_break_max"], 0.6)
        self.assertEqual(nightfall["bonuses"]["defence_break_rounds"], 1)
        self.assertEqual(self.helcurt["bonuses"]["defence_break_min"], 0.3)
        self.assertEqual(self.helcurt["bonuses"]["defence_break_max"], 0.6)
        self.assertEqual(self.helcurt["bonuses"]["defence_break_rounds"], 1)
        self.assertIn("30%", nightfall["description"])
        self.assertIn("60%", nightfall["description"])

        bonuses = AvatarBonuses(
            defence_break_min=self.helcurt["bonuses"]["defence_break_min"],
            defence_break_max=self.helcurt["bonuses"]["defence_break_max"],
            defence_break_rounds=self.helcurt["bonuses"]["defence_break_rounds"],
        )
        with patch("random.uniform", side_effect=lambda lo, hi: lo):
            self.assertAlmostEqual(bonuses.roll_defence_break(1), 0.30)
        with patch("random.uniform", side_effect=lambda lo, hi: hi):
            self.assertAlmostEqual(bonuses.roll_defence_break(1), 0.60)
        self.assertEqual(bonuses.roll_defence_break(2), 0.0)
        self.assertEqual(bonuses.roll_defence_break(3), 0.0)

        sess = SimpleNamespace(
            round=1,
            avatar_bonuses={"p": bonuses},
            skills_manager=None,
            original_generation=None,
        )
        with patch("random.uniform", side_effect=lambda lo, hi: hi):
            new_stats, logs = apply_defence_break(sess, "p", {"defense": 200})
        self.assertEqual(new_stats["defense"], 80)
        self.assertTrue(any("60%" in l for l in logs))

        sess.round = 2
        new_stats_r2, logs_r2 = apply_defence_break(sess, "p", {"defense": 200})
        self.assertEqual(new_stats_r2["defense"], 200)
        self.assertEqual(logs_r2, [])


class TestInfinityAchilles(unittest.TestCase):
    def test_infinity_attack_stacks_30_pct_every_two_rounds_permanently(self):
        blade = copy.deepcopy(REGISTRY.find_bey("Infinity Achilles"))
        self.assertIsNotNone(blade)
        foe = {
            "id": "BB_DUMMY",
            "name": "Dummy",
            "type": "Balance",
            "stats": {"hp": 100, "attack": 100, "defense": 100, "stamina": 100, "special": 100},
            "abilities": [],
        }
        sess = SimpleNamespace(
            blades={"p": blade, "e": foe},
            hp={"p": 1500, "e": 1500},
            max_hp_per_player={"p": 1500, "e": 1500},
            max_hp=1500,
            battle_stats={"p": dict(blade["stats"]), "e": dict(foe["stats"])},
            moves={"p": MOVE_ATTACK, "e": MOVE_ATTACK},
            round=1,
            chain_handler=MagicMock(),
            stamina_manager=SimpleNamespace(stamina={"p": 10.0, "e": 10.0}, max_stamina={"p": 15.0, "e": 15.0}, gauge={"p": 0, "e": 0}),
            type_gimmicks=None,
            defer_landed_hit_effects=False,
        )
        sess.chain_handler.resolve.return_value = []
        sess.status = StatusManager(sess)
        sess.ability = AbilityEngine(sess)

        damages = {}
        for rnd in range(1, 7):
            sess.round = rnd
            sess.ability.apply_dot_tick_extras("p", blade)
            dmg, _, _ = sess.ability.apply("p", "e", blade, foe, MOVE_ATTACK, "win", 100, 0)
            damages[rnd] = dmg
            sess.ability.tick_dmg_amps()
            sess.ability.tick_extras()

        # Round 1: 0 stacks -> 100; Round 2 & 3: 1 stack (+30%) -> 130; Round 4 & 5: +60% -> 160; Round 6: +90% -> 190
        self.assertEqual(damages[1], 100)
        self.assertEqual(damages[2], 130)
        self.assertEqual(damages[3], 130)
        self.assertEqual(damages[4], 160)
        self.assertEqual(damages[5], 160)
        self.assertEqual(damages[6], 190)
        self.assertAlmostEqual(sess.status.get_dmg_amp("p"), 0.9, places=4)
        self.assertEqual(sess.ability.counters.get(("p", "infinity_ring_charge")), 3)


if __name__ == "__main__":
    unittest.main()
