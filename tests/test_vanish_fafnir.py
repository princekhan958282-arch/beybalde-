"""Tests for BB008 Vanish Fafnir reactive Spin Absorb rework."""
import copy
import unittest
from unittest.mock import patch

from tools import sim_story as H
from utils.character_registry import load_beys


class VanishFafnirTests(unittest.IsolatedAsyncioTestCase):
    def test_schema_and_special_stat_alignment(self):
        blade = load_beys()["Vanish Fafnir"]
        self.assertEqual(blade["id"], "BB008")
        self.assertEqual(blade["ability"], blade["abilities"][0])
        self.assertEqual(blade["stats"]["special"], blade["special_move"]["total_damage"])
        self.assertEqual(blade["stats"]["special"], 110)

    async def _battle(self, foe_name: str, level: int = 100):
        beys = load_beys()
        vf = copy.deepcopy(beys["Vanish Fafnir"])
        ob = copy.deepcopy(beys[foe_name])
        s = await H.BattleSession.create(
            None, H.FakeChannel(),
            H.FakePlayer(101, "Vanish Fafnir"), H.FakePlayer(102, foe_name),
            vf, ob, payout=False, avatars_enabled=False, bey_level=level,
        )
        s.type_gimmicks.rng = lambda: 0.99
        return s

    async def test_no_passive_drain_without_hit_vs_right_spin(self):
        s = await self._battle("Victory Valkyrie", level=100)
        s.moves = {"101": "stamina", "102": "charge"}
        foe_before = s.stamina_manager.stamina["102"]
        with patch("random.random", return_value=0.5):
            await s._BattleSession__resolve_round_body()
        # Charge costs ~2 stamina + tiny passive trickle regen; no passive 2.0 drain occurred
        self.assertGreater(foe_before - s.stamina_manager.stamina["102"], 1.0)
        self.assertLess(foe_before - s.stamina_manager.stamina["102"], 2.5)

    async def test_reactive_drain_vs_right_spin_and_stamina_types(self):
        s = await self._battle("Victory Valkyrie", level=100)
        s.stamina_manager.stamina["101"] = 10.0
        before_vf = s.stamina_manager.stamina["101"]
        before_vv = s.stamina_manager.stamina["102"]
        s.moves = {"101": "stamina", "102": "attack"}
        with patch("random.random", return_value=0.5):
            await s._BattleSession__resolve_round_body()
        self.assertLess(before_vv - s.stamina_manager.stamina["102"], 4.5)
        self.assertGreater(s.stamina_manager.stamina["101"], before_vf)

        # Right-spin Stamina type drains 1.5 total on hit
        s2 = await self._battle("Heaven Pegasus", level=100)
        s2.stamina_manager.stamina["101"] = 10.0
        _, _ = s2.ability._fire("on_take_damage", "101", "102", s2.blades["101"], "attack", "win", 100, 0, [])
        self.assertAlmostEqual(s2.stamina_manager.stamina["101"], 11.5, places=1)

    async def test_left_spin_percentage_reduction_and_softer_wobble(self):
        s = await self._battle("Guilty Longinus", level=100)
        logs = []
        dmg, _ = s.ability._fire("on_take_damage", "101", "102", s.blades["101"], "attack", "win", 200, 0, logs)
        self.assertEqual(dmg, 176)  # 12% off 200 = 24 reduced
        stab_before = s.stability_manager.stability["101"]
        s.ability._fire("passive", "101", "102", s.blades["101"], "attack", "win", 0, 0, logs)
        self.assertEqual(stab_before - s.stability_manager.stability["101"], 3)

    async def test_dual_spin_and_vanishing_maw_drain(self):
        s = await self._battle("Spriggan Requiem", level=100)
        s.stamina_manager.stamina["101"] = 10.0
        before_sr = s.stamina_manager.stamina["102"]
        logs = []
        _, _ = s.ability._fire("on_take_damage", "101", "102", s.blades["101"], "attack", "win", 100, 0, logs)
        self.assertAlmostEqual(s.stamina_manager.stamina["101"], 10.5, places=1)
        self.assertAlmostEqual(before_sr - s.stamina_manager.stamina["102"], 0.5, places=1)

        before_sr_2 = s.stamina_manager.stamina["102"]
        _, _ = s.ability._fire("on_special", "101", "102", s.blades["101"], "special", "win", 110, 0, logs)
        self.assertAlmostEqual(before_sr_2 - s.stamina_manager.stamina["102"], 1.5, places=1)
        self.assertAlmostEqual(s.stamina_manager.stamina["101"], 12.0, places=1)


if __name__ == "__main__":
    unittest.main()
