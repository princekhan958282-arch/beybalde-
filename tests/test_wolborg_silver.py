"""Dry-run & unit tests for Wolborg (Custom Silver Ver.) v2 and Bit Beast avatar."""
from __future__ import annotations

import json
import unittest
from pathlib import Path
from types import SimpleNamespace

from cogs.battle import wolborg as W

ROOT = Path(__file__).resolve().parents[1]


class _FakeStaminaManager:
    def __init__(self, stamina: dict[str, float], caps: dict[str, float]):
        self.stamina = dict(stamina)
        self.max_stamina = dict(caps)

    def cap_for(self, key: str) -> float:
        return float(self.max_stamina[key])


def _make_session(
    *,
    w_hp: int = 1275,
    o_hp: int = 1200,
    w_sta: float = 10.0,
    o_sta: float = 10.0,
    w_cap: float = 10.0,
    o_cap: float = 10.0,
    o_spin: str = "Left",
):
    w_blade = json.loads((ROOT / "beys" / "wolborg_silver.json").read_text(encoding="utf-8"))
    o_blade = {"id": "BB001", "name": "Bloody Longinus", "spin_direction": o_spin, "stats": {"hp": 75, "attack": 112, "defense": 80, "stamina": 92, "special": 120}}
    return SimpleNamespace(
        blades={"p1": w_blade, "p2": o_blade},
        hp={"p1": w_hp, "p2": o_hp},
        stamina_manager=_FakeStaminaManager({"p1": w_sta, "p2": o_sta}, {"p1": w_cap, "p2": o_cap}),
        finished=False,
    )


class TestWolborgSilverV2(unittest.TestCase):
    def test_1_stack_gain_caps_at_4_and_stops_at_0_sta(self):
        s = _make_session()
        logs: list[str] = []
        for _ in range(6):
            W.add_stack(s, "p1", logs)
        self.assertEqual(W.get_state(s, "p1")["permafrost_stacks"], 4)

        s_dead = _make_session(w_sta=0.0)
        self.assertFalse(W.add_stack(s_dead, "p1", []))
        self.assertEqual(W.get_state(s_dead, "p1")["permafrost_stacks"], 0)
        self.assertFalse(W.can_awaken(s_dead, "p1"))

    def test_2_true_frost_reflect_ignores_def_and_kos_attacker(self):
        s = _make_session(o_hp=15)
        logs: list[str] = []
        reflected = W.true_frost_reflect(s, "p1", "p2", raw_dmg=100, logs=logs)
        self.assertEqual(reflected, 15)
        self.assertEqual(s.hp["p2"], 0)
        self.assertTrue(any("KO!" in line for line in logs))

    def test_3_sub_zero_counter_triggers_in_base_and_consumes_stacks(self):
        s = _make_session(w_sta=3.0, w_cap=10.0)  # 30% STA -> Freezing Orbit active
        st = W.get_state(s, "p1")
        st["permafrost_stacks"] = 4
        logs: list[str] = []
        dmg, forced_crit = W.maybe_sub_zero_counter(s, "p1", "p2", 100, logs)
        self.assertTrue(forced_crit)
        # 100 * 1.20 (Freezing Orbit) * 1.40 (Sub-Zero) * 1.50 (Crit) = 252
        self.assertEqual(dmg, 252)
        self.assertEqual(st["permafrost_stacks"], 0)
        self.assertEqual(W.get_state(s, "p2")["chilled_turns"], 2)
        self.assertAlmostEqual(W.get_state(s, "p2")["chilled_atk_mod"], -0.20)

    def test_4_awakened_special_5th_hit_recoil_siphon_lock_reset_and_no_heal_at_0_sta(self):
        s = _make_session(w_hp=1275, o_hp=1500, w_sta=5.0, o_sta=10.0, w_cap=15.0)
        st = W.get_state(s, "p1")
        st["permafrost_stacks"] = 4
        ok, _ = W.awaken(s, "p1")
        self.assertTrue(ok)
        # Double-awaken rejected
        ok2, _ = W.awaken(s, "p1")
        self.assertFalse(ok2)

        logs: list[str] = []
        actual, info = W.resolve_special(
            s, "p1", "p2", s.blades["p1"], s.blades["p2"],
            special_stat=77, defender_def=80, logs=logs,
        )
        self.assertTrue(info["awakened"])
        self.assertEqual(len(info["hits"]), 5)
        self.assertEqual(info["state_after"], "base")
        self.assertEqual(info["stacks_after"], 0)
        self.assertGreater(actual, 0)
        # Effective recoil = 14% of finisher damage (20% raw * 0.70 Wing Engine)
        self.assertEqual(info["recoil_taken"], round(info["finisher_dmg"] * 0.20 * 0.70))
        # Siphon = 28% of 10.0 = 2.8
        self.assertAlmostEqual(info["siphoned"], 2.8)
        # Target debuffs
        ost = W.get_state(s, "p2")
        self.assertEqual(ost["frozen_lock_turns"], 1)
        self.assertEqual(ost["chilled_turns"], 2)
        self.assertAlmostEqual(ost["chilled_atk_mod"], -0.25)

        # Post-0 STA recovery strictly blocked
        s_zero = _make_session(w_sta=0.0, o_sta=10.0)
        logs2: list[str] = []
        _, info2 = W.resolve_special(
            s_zero, "p1", "p2", s_zero.blades["p1"], s_zero.blades["p2"],
            special_stat=77, defender_def=80, logs=logs2,
        )
        self.assertEqual(info2["siphoned"], 0.0)
        self.assertEqual(info2["recovered"], 0.0)
        self.assertEqual(s_zero.stamina_manager.stamina["p1"], 0.0)

    def test_5_left_spin_steal_and_debuff_ticking(self):
        s = _make_session(w_sta=5.0, o_sta=0.3, o_spin="Left")
        logs: list[str] = []
        W.apply_left_spin_steal(s, "p1", "p2", logs)
        # Capped at opponent's remaining 0.3 STA
        self.assertAlmostEqual(s.stamina_manager.stamina["p2"], 0.0)
        self.assertAlmostEqual(s.stamina_manager.stamina["p1"], 5.3)

        # Debuff expiration clears chilled_atk_mod
        W.apply_chilled(s, "p2", awakened=True)
        W.apply_frozen_lock(s, "p2")
        W.end_round(s, logs)
        self.assertEqual(W.get_state(s, "p2")["frozen_lock_turns"], 0)
        self.assertEqual(W.get_state(s, "p2")["chilled_turns"], 1)
        W.end_round(s, logs)
        self.assertEqual(W.get_state(s, "p2")["chilled_turns"], 0)
        self.assertEqual(W.get_state(s, "p2")["chilled_atk_mod"], 0.0)

    def test_6_wolborg_bey_and_bit_beast_avatar_json_integrity(self):
        bey = json.loads((ROOT / "beys" / "wolborg_silver.json").read_text(encoding="utf-8"))
        disk = json.loads((ROOT / "parts" / "disks" / "wolborg_silver_default_disk.json").read_text(encoding="utf-8"))
        driver = json.loads((ROOT / "parts" / "drivers" / "wolborg_silver_default_driver.json").read_text(encoding="utf-8"))
        self.assertEqual(bey["id"], "wolborg_silver")
        self.assertTrue(bey.get("winter_exclusive"))
        self.assertEqual(sum(bey["stats"].values()), 680)
        for stat in ("hp", "attack", "defense", "stamina"):
            self.assertEqual(
                bey["main_frame"][stat] + disk["stats"][stat] + driver["stats"][stat],
                bey["stats"][stat],
            )
        avatar = json.loads((ROOT / "avatars" / "wolborg.json").read_text(encoding="utf-8"))
        self.assertEqual(avatar["id"], "avatar_bb_wolborg")
        self.assertEqual(avatar["rarity"], "Bit Beast")
        self.assertTrue(avatar.get("winter_exclusive"))
        self.assertEqual(len(avatar["skills"]), 3)
        tala = json.loads((ROOT / "avatars" / "tala.json").read_text(encoding="utf-8"))
        self.assertEqual(tala["id"], "avatar_og_tala")
        self.assertEqual(tala["rarity"], "Exclusive")
        self.assertTrue(tala.get("winter_exclusive"))
        self.assertEqual(tala["base_stats_v1"]["total"], 495)
        self.assertEqual(len(tala["skills"]), 3)

    def test_7_tala_boss_iq5_solo_only_and_winter_rewards(self):
        import importlib.util
        import sys
        import types
        from cogs.events import christmas_core as xmas

        pkg = types.ModuleType("_tala_test_pkg")
        pkg.__path__ = [str(ROOT / "cogs" / "battle" / "boss")]
        sys.modules.setdefault("_tala_test_pkg", pkg)
        spec_ab = importlib.util.spec_from_file_location(
            "_tala_test_pkg.boss_abilities",
            ROOT / "cogs" / "battle" / "boss" / "boss_abilities.py",
        )
        mod_ab = importlib.util.module_from_spec(spec_ab)
        sys.modules["_tala_test_pkg.boss_abilities"] = mod_ab
        spec_ab.loader.exec_module(mod_ab)
        spec_tl = importlib.util.spec_from_file_location(
            "_tala_test_pkg.tala",
            ROOT / "cogs" / "battle" / "boss" / "tala.py",
        )
        tl = importlib.util.module_from_spec(spec_tl)
        sys.modules["_tala_test_pkg.tala"] = tl
        spec_tl.loader.exec_module(tl)

        self.assertEqual(tl.TALA["ai_difficulty"], "grandmaster")
        self.assertEqual(tl.TALA["avatar_id"], "avatar_og_tala")
        self.assertEqual(tl.TALA["bit_beast_id"], "avatar_bb_wolborg")
        self.assertTrue(tl.TALA["solo_only"])
        self.assertEqual(tl.TALA["reward"]["winter_boxes"], 1)
        self.assertEqual(tl.TALA["reward"]["winter_coupons"], 1)
        self.assertIn("1585383241060454591", tl.TALA["image_url"])

        st = tl.new_state()
        for _ in range(5):
            st.add_stack()
        self.assertEqual(st.permafrost_stacks, 4)
        self.assertTrue(st.awakened)

        # Energy ticking + Tala Avatar & Wolborg Bit Beast skills
        for _ in range(7):
            st.tick_energy()
        self.assertEqual(st.blader_energy, 100)
        self.assertEqual(st.bit_beast_energy, 100)
        av_res = st.use_avatar_skill(boss_sta=5.0, boss_hp=1000)
        self.assertEqual(av_res["name"], "Sub-Zero Command: Novae Rog")
        self.assertEqual(av_res["heal_hp"], 200)
        # No heal at 0 STA
        bb_res = st.use_bit_beast_skill(boss_sta=0.0, boss_hp=1000)
        self.assertEqual(bb_res["name"], "Absolute Zero: Crystal Fang Tempest")
        self.assertEqual(bb_res["heal_hp"], 0)

        clone = st.copy()
        clone.permafrost_stacks = 0
        self.assertEqual(st.permafrost_stacks, 4)

        profile: dict = {}
        xmas.grant_presents(profile, tl.TALA["reward"]["winter_boxes"])
        xmas.grant_winter_coupons(profile, tl.TALA["reward"]["winter_coupons"])
        self.assertEqual(profile["xmas_2026"]["presents"], 1)
        self.assertEqual(profile["xmas_2026"]["winter_coupons"], 1)


if __name__ == "__main__":
    unittest.main()
