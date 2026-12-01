"""Comprehensive unit and integration tests for Diablo Fusion (BB173)."""
import asyncio
import copy
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from cogs.abilities.ability_engine import AbilityEngine
from cogs.abilities.type_system import TypeModifiers
from cogs.battle.attack_manager import AttackManager
from cogs.battle.session import BattleSession
from cogs.battle.stability_manager import StabilityManager
from cogs.battle.stamina_manager import StaminaManager
from cogs.battle.status_manager import StatusManager
from cogs.battle.type_gimmicks import TypeGimmickEngine, passive_stat_multiplier
from cogs.core.constants import MOVE_ATTACK, MOVE_CHARGE, MOVE_DEFENSE, MOVE_SPECIAL, MOVE_STAMINA
from cogs.economy.shop import _load_booster_pool
from cogs.spawn.spawn import _pick_random_beyblade, _roll_hidden_spawn
from cogs.tournament.tournament import draft_pool
from utils import bey_levels as BL
from utils.character_registry import REGISTRY, load_beys
from utils.hp_system import max_hp_for_blade


class DummySession:
    """Lightweight BattleSession stub for isolated Diablo Fusion tests."""

    def __init__(self, blade_p1, blade_p2, *, use_type_gimmicks=True):
        self.blades = {"p1": copy.deepcopy(blade_p1), "p2": copy.deepcopy(blade_p2)}
        self.battle_stats = {
            "p1": dict(self.blades["p1"].get("stats", {})),
            "p2": dict(self.blades["p2"].get("stats", {})),
        }
        self.max_hp_per_player = {
            "p1": max_hp_for_blade(self.blades["p1"]),
            "p2": max_hp_for_blade(self.blades["p2"]),
        }
        self.hp = dict(self.max_hp_per_player)
        self.max_hp = max(self.hp.values())
        self.type_mods = {
            "p1": TypeModifiers(self.blades["p1"], stats=self.battle_stats["p1"]),
            "p2": TypeModifiers(self.blades["p2"], stats=self.battle_stats["p2"]),
        }
        self.type_gimmicks = (
            TypeGimmickEngine(
                {"p1": self.blades["p1"].get("type"), "p2": self.blades["p2"].get("type")},
                blades=self.blades,
            )
            if use_type_gimmicks
            else None
        )
        self.stamina_manager = StaminaManager(self.blades, effective_stats=self.battle_stats)
        self.stability_manager = StabilityManager(self.blades, self.type_mods)
        self.status = StatusManager(self)
        self.chain_handler = MagicMock()
        self.chain_handler.resolve.return_value = []
        self.ability = AbilityEngine(self)
        self.stability_manager.ability_engine = self.ability
        self.attack_manager = AttackManager(self)
        self.defense_manager = MagicMock()
        self.defense_manager.preprocess_defender_stats.side_effect = (
            lambda mkey, okey, mblade, oblade, ostats, **kw: (ostats, [])
        )
        self.stat_mult = {"p1": 1.0, "p2": 1.0}
        self.round = 1
        self.moves = {"p1": MOVE_ATTACK, "p2": MOVE_STAMINA}
        self.last_moves = {"p1": MOVE_ATTACK, "p2": MOVE_STAMINA}
        self.defer_landed_hit_effects = False


def _make_dummy_player(uid: int, name: str):
    return SimpleNamespace(
        id=uid,
        display_name=name,
        mention=f"<@{uid}>",
        bot=True,
        display_avatar=SimpleNamespace(url="https://cdn.discordapp.com/embed/avatars/0.png"),
    )


class TestDiabloFusion(unittest.TestCase):
    def setUp(self):
        self.blade = REGISTRY.find_bey("Diablo Fusion")
        self.assertIsNotNone(self.blade, "Diablo Fusion (BB173) must be registered")
        self.foe = {
            "id": "BB_FOE",
            "name": "Target Dummy",
            "type": "Attack",
            "rarity": "Legendary",
            "spin_direction": "Right",
            "stats": {"hp": 120, "attack": 120, "defense": 100, "stamina": 100, "special": 120},
            "abilities": [],
            "special_move": {"name": "Dummy Slash", "hits": 1, "damage_per_hit": 120, "total_damage": 120},
        }

    def test_01_metadata_stats_parts_and_hp_balance(self):
        b = self.blade
        self.assertEqual(b["id"], "BB173")
        self.assertEqual(b["name"], "Diablo Fusion")
        self.assertEqual(b["rarity"], "Mythic")
        self.assertEqual(b["type"], "Balance")
        self.assertEqual(b["spin_direction"], "Left")
        self.assertFalse(b["can_spawn"])
        self.assertFalse(b["spawn_enabled"])
        self.assertTrue(b["event_exclusive"])
        self.assertFalse(b["booster_exclusive"])
        self.assertFalse(b["tournament_exclusive"])

        base_url = b["assets"]["base"]["image_url"]
        awk_url = b["assets"]["awakened"]["image_url"]
        self.assertEqual(b["image_url"], base_url)
        self.assertEqual(b["awakened_image_url"], awk_url)
        self.assertNotEqual(base_url, awk_url)

        stats = b["stats"]
        self.assertEqual(stats, {"hp": 135, "attack": 127, "defense": 104, "stamina": 130, "special": 180})
        self.assertEqual(sum(stats.values()), 676)

        disk = REGISTRY.part(b["default_parts"]["disk"])
        driver = REGISTRY.part(b["default_parts"]["driver"])
        self.assertIsNotNone(disk)
        self.assertIsNotNone(driver)
        mf = b["main_frame"]
        for s in ("hp", "attack", "defense", "stamina"):
            self.assertEqual(mf[s] + disk["stats"][s] + driver["stats"][s], stats[s])

        # Level 100 stock HP must stay within 2,000-3,000
        for iv in (0, BL.IV_MAX):
            lvl_stats = BL.stats_at(b, BL.MAX_LEVEL, {"hp": iv})
            hp = int(max_hp_for_blade(dict(b, stats=lvl_stats)) * passive_stat_multiplier(b["type"], "hp"))
            self.assertTrue(2000 <= hp <= 3000, f"Lv100 HP {hp} out of bounds")

    def test_02_excluded_from_wild_spawns_drafts_and_boosters(self):
        all_beys = load_beys()
        self.assertIn("Diablo Fusion", all_beys)

        # Even if only Diablo Fusion is passed to spawn helpers, it must never be picked
        only_diablo = {"Diablo Fusion": all_beys["Diablo Fusion"]}
        self.assertIsNone(_pick_random_beyblade(only_diablo))
        self.assertIsNone(_roll_hidden_spawn(only_diablo))

        # Tournament draft and booster pools must exclude it
        self.assertNotIn("Diablo Fusion", {b["name"] for b in draft_pool()})
        self.assertNotIn("Diablo Fusion", {b["name"] for b in _load_booster_pool()})

    def test_03_fang_barrage_base_stability_and_stamina(self):
        sess = DummySession(self.blade, self.foe)
        b1 = sess.blades["p1"]
        b2 = sess.blades["p2"]
        sess.stamina_manager.stamina["p1"] = 5.0
        stab_before = sess.stability_manager.stability["p2"]

        dmg, _, _, logs = sess.attack_manager.resolve_pair(
            "p1", "p2", MOVE_ATTACK, MOVE_STAMINA,
            b1, b2, sess.battle_stats["p1"], sess.battle_stats["p2"],
        )
        self.assertGreater(dmg, 0)
        # 2 stability damage from Fang Barrage (no Attack type-edge since Diablo is Balance)
        self.assertEqual(sess.stability_manager.stability["p2"], stab_before - 2)
        # +0.1 stamina recovered
        self.assertAlmostEqual(sess.stamina_manager.stamina["p1"], 5.1, places=2)
        self.assertTrue(any("Fang Barrage" in l for l in logs))

    def test_04_diablo_starfall_special_3_hits_and_12_stability(self):
        sess = DummySession(self.blade, self.foe)
        b1 = sess.blades["p1"]
        b2 = sess.blades["p2"]
        stab_before = sess.stability_manager.stability["p2"]

        dmg, logs = sess.attack_manager._resolve_special("p1", "p2", MOVE_SPECIAL, b1, b2, [])
        self.assertEqual(dmg, 180)
        # 3 hits * 4 stability damage = 12 stability damage
        self.assertEqual(sess.stability_manager.stability["p2"], stab_before - 12)
        self.assertEqual(sum("Hit " in l and "/3" in l for l in logs), 3)

    def test_05_cosmic_overdrive_activation_buffs_drawbacks_and_6_turn_revert(self):
        sess = DummySession(self.blade, self.foe)
        b1 = sess.blades["p1"]
        b2 = sess.blades["p2"]
        max_hp = sess.max_hp_per_player["p1"]

        # Above 40% HP: should NOT awaken
        sess.hp["p1"] = int(max_hp * 0.45)
        logs = []
        sess.ability.check_awakening_thresholds(logs)
        self.assertEqual(b1["name"], "Diablo Fusion")
        self.assertFalse(b1.get("is_awakened", False))

        # Below 40% HP: activates Cosmic Overdrive
        sess.hp["p1"] = int(max_hp * 0.39)
        sess.ability.check_awakening_thresholds(logs)
        self.assertEqual(b1["name"], "Awakened Diablo")
        self.assertEqual(b1.get("active_asset_name"), "Awakened Diablo")
        self.assertEqual(b1["image_url"], self.blade["assets"]["awakened"]["image_url"])
        self.assertTrue(b1.get("is_awakened"))
        self.assertEqual(sess.ability.modes.get("p1"), "cosmic_overdrive")
        self.assertTrue(any("Cosmic Overdrive activates! Transformed into Awakened Diablo for 6 turns!" in l for l in logs))

        # Stamina cost multiplied by 1.2x on all actions
        base_sess = DummySession(self.blade, self.foe)
        for mv in (MOVE_ATTACK, MOVE_DEFENSE, MOVE_CHARGE, MOVE_SPECIAL):
            expected = round(base_sess.stamina_manager.cost_for("p1", mv) * 1.2, 2)
            self.assertAlmostEqual(sess.stamina_manager.cost_for("p1", mv), expected, places=2)

        # Enhanced Fang Barrage deals 6 stability damage + 0.1 stamina
        sess.stamina_manager.stamina["p1"] = 5.0
        stab_before = sess.stability_manager.stability["p2"]
        sess.attack_manager.resolve_pair(
            "p1", "p2", MOVE_ATTACK, MOVE_STAMINA,
            b1, b2, sess.battle_stats["p1"], sess.battle_stats["p2"],
        )
        self.assertEqual(sess.stability_manager.stability["p2"], stab_before - 6)
        self.assertAlmostEqual(sess.stamina_manager.stamina["p1"], 5.1, places=2)

        # Direct damage reduction: 46% reduction (0.54 multiplier)
        dmg_out, _, dr_logs = sess.ability.apply("p2", "p1", b2, b1, MOVE_ATTACK, "win", 100, 0)
        self.assertEqual(dmg_out, 54)
        self.assertTrue(any("46%" in l for l in dr_logs))

        # Enemy crit chance reduction: -0.25 from crit roll threshold
        self.assertAlmostEqual(sess.ability.incoming_crit_chance_reduction("p1"), 0.25, places=4)
        # 25% crit chance becomes 0% -> even roll 0.01 fails
        with patch("random.random", return_value=0.01):
            self.assertFalse(sess.attack_manager._roll_critical_hit(0.25, defender_key="p1"))
        # 40% crit chance becomes 15% -> roll 0.10 succeeds, roll 0.20 fails
        with patch("random.random", return_value=0.10):
            self.assertTrue(sess.attack_manager._roll_critical_hit(0.40, defender_key="p1"))
        with patch("random.random", return_value=0.20):
            self.assertFalse(sess.attack_manager._roll_critical_hit(0.40, defender_key="p1"))

        # Enemy crit damage mitigation: 50% reduction to bonus crit damage
        # With 2.0x crit (bonus = +100%) -> effective mult = 1.5x; then 46% DR -> ceil(100*1.5)=150, 150 - ceil(150*0.46)=81
        sess.attack_manager._active_crit_hits["p2"] = (2.0, 0.0, False)
        crit_dmg, _, _ = sess.ability.apply("p2", "p1", b2, b1, MOVE_ATTACK, "win", 100, 0)
        self.assertEqual(crit_dmg, 81)

        # Duration: remains active for turns 1..5, expires on 6th tick
        for turn in range(1, 6):
            sess.ability.tick_extras()
            self.assertTrue(b1.get("is_awakened"), f"Should still be awakened after {turn} tick(s)")
            self.assertEqual(b1["name"], "Awakened Diablo")

        expire_logs = sess.ability.tick_extras()
        self.assertFalse(b1.get("is_awakened"))
        self.assertEqual(b1["name"], "Diablo Fusion")
        self.assertEqual(b1.get("active_asset_name"), "Diablo fusion")
        self.assertEqual(b1["image_url"], self.blade["assets"]["base"]["image_url"])
        self.assertEqual(sess.ability.modes.get("p1"), "")
        self.assertTrue(any("Cosmic Overdrive" in l and "Diablo Fusion" in l for l in expire_logs))

        # Stamina cost multiplier reverted back to 1.0x
        for mv in (MOVE_ATTACK, MOVE_DEFENSE, MOVE_CHARGE, MOVE_SPECIAL):
            self.assertAlmostEqual(
                sess.stamina_manager.cost_for("p1", mv),
                base_sess.stamina_manager.cost_for("p1", mv),
                places=2,
            )

        # Direct DR and crit mitigation reverted
        self.assertEqual(sess.ability.incoming_crit_chance_reduction("p1"), 0.0)
        dmg_after, _, _ = sess.ability.apply("p2", "p1", b2, b1, MOVE_ATTACK, "win", 100, 0)
        self.assertEqual(dmg_after, 100)

        # Cannot trigger Cosmic Overdrive a second time in the same battle
        again_logs = []
        sess.ability.check_awakening_thresholds(again_logs)
        self.assertFalse(b1.get("is_awakened"))
        self.assertEqual(again_logs, [])

    def test_06_full_battle_session_round_awakening_and_expiry(self):
        p1 = _make_dummy_player(101, "BladerOne")
        p2 = _make_dummy_player(102, "BladerTwo")
        channel = SimpleNamespace(
            id=999,
            guild=SimpleNamespace(id=888),
            send=AsyncMock(),
        )
        session = BattleSession(None, channel, p1, p2, self.blade, self.foe, payout=False, avatars_enabled=False)
        k1, k2 = "101", "102"
        # Put Diablo Fusion just above 40% so one hit pushes it below 40%
        max_hp = session.max_hp_per_player[k1]
        session.hp[k1] = int(max_hp * 0.41)

        async def run_rounds():
            with patch("utils.image_generator.CARD_ENABLED", False), \
                 patch("random.random", return_value=0.99):
                # Round 1: foe attacks Diablo Fusion -> drops below 40% -> awakens at end of Round 1
                session.moves = {k1: MOVE_STAMINA, k2: MOVE_ATTACK}
                await session._BattleSession__resolve_round_body()
                self.assertEqual(session.blades[k1]["name"], "Awakened Diablo")
                self.assertTrue(session.blades[k1].get("is_awakened"))

                # Rounds 2..7: 6 active turns in Awakened Diablo (keep HP alive)
                for _r in range(6):
                    session.hp[k1] = max(200, session.hp[k1])
                    session.stamina_manager.stamina[k1] = 15.0
                    session.stamina_manager.stamina[k2] = 15.0
                    session.stability_manager.stability[k1] = 100
                    session.stability_manager.stability[k2] = 100
                    session.moves = {k1: MOVE_CHARGE, k2: MOVE_CHARGE}
                    await session._BattleSession__resolve_round_body()

                # After the 6th awakened turn resolves, it must have reverted to Diablo Fusion
                self.assertEqual(session.blades[k1]["name"], "Diablo Fusion")
                self.assertFalse(session.blades[k1].get("is_awakened"))
                self.assertEqual(session.blades[k1]["image_url"], self.blade["assets"]["base"]["image_url"])

        asyncio.run(run_rounds())

    def test_07_boss_blade_kit_and_prime_whisper_guard(self):
        from cogs.battle.boss.blade_abilities import BladeKit
        kit = BladeKit(self.blade)
        # Mode-gated Cosmic Overdrive DR must not apply unconditionally from round 1 in boss fights
        self.assertEqual(kit.reduction, 0.0)

        # Prime Whisper declined/handled by _check_corruption_intercept must not re-fire in check_awakening_thresholds
        pw = REGISTRY.find_bey("Prime Whisper")
        self.assertIsNotNone(pw)
        p1 = _make_dummy_player(201, "PW")
        p2 = _make_dummy_player(202, "Foe")
        ch = SimpleNamespace(id=998, guild=SimpleNamespace(id=887), send=AsyncMock())
        sess = BattleSession(None, ch, p1, p2, pw, self.foe, payout=False, avatars_enabled=False)
        sess.hp["201"] = 100
        sess._is_npc = lambda _p: False
        # Simulate player declining Dark Mode in _check_corruption_intercept
        with patch("cogs.battle.session._CorruptionAwakenView") as mock_view_cls:
            inst = MagicMock()
            inst.wait = AsyncMock()
            inst.chosen = False
            mock_view_cls.return_value = inst
            asyncio.run(sess._check_corruption_intercept([]))
        self.assertFalse(sess.blades["201"].get("is_awakened", False))
        logs = []
        sess.ability.check_awakening_thresholds(logs)
        self.assertFalse(sess.blades["201"].get("is_awakened", False))
        self.assertEqual(logs, [])


if __name__ == "__main__":
    unittest.main()
