"""Tests for GeneticEngine: multi-passive traits, per_hit/on_any_hit, generic crits & multi-hit, and Boss parity."""
import copy
import math
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from cogs.abilities.ability_engine import AbilityEngine
from cogs.abilities.genetic_engine import (
    MAX_BURST_RESIST_PCT,
    MAX_KO_RESIST_PCT,
    GeneticEngine,
)
from cogs.battle.attack_manager import AttackManager
from cogs.battle.boss import boss_ai
from cogs.battle.boss.blade_abilities import BladeKit
from cogs.battle.constants import MOVE_ATTACK, MOVE_CHARGE, MOVE_DEFENSE, MOVE_SPECIAL
from cogs.battle.damage_filter import DamageFilter
from cogs.battle.session import BattleSession
from cogs.battle.stability_manager import StabilityManager
from cogs.battle.status_manager import StatusManager
from utils import database as DB
from utils.character_registry import load_beys


class _MemStore:
    def __init__(self) -> None:
        self.data: dict = {}

    def get_one(self, uid):
        v = self.data.get(str(uid))
        return copy.deepcopy(v) if v is not None else None

    def put_one(self, uid, prof, touch=True):
        self.data[str(uid)] = copy.deepcopy(prof)

    def mutate_one(self, uid, fn, touch=True):
        prof, res = fn(self.get_one(uid))
        if prof is not None:
            self.put_one(uid, prof, touch=touch)
        return res

    def has(self, uid):
        return str(uid) in self.data


class _FakeMessage:
    def __init__(self, payload):
        self.payload = payload

    async def edit(self, **kw):
        self.payload.update(kw)
        return self

    async def delete(self):
        pass


class _FakeChannel:
    id = 880011

    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send(self, *args, **kw):
        self.sent.append(kw)
        return _FakeMessage(dict(kw))


class _FakePlayer:
    def __init__(self, uid: int, name: str) -> None:
        self.id = int(uid)
        self.display_name = name
        self.name = name
        self.bot = False
        self.mention = f"<@{uid}>"


def _make_stub_engine() -> AbilityEngine:
    """Build a minimal offline AbilityEngine without touching global DB stores."""
    session = SimpleNamespace(
        hp={"101": 2500, "102": 2500},
        max_hp_per_player={"101": 2500, "102": 2500},
        bey_levels={"101": 100, "102": 100},
        blades={"101": {"name": "A", "spin_direction": "Right", "stats": {}},
                "102": {"name": "B", "spin_direction": "Right", "stats": {}}},
        ability_2_disabled={"101": False, "102": False},
        type_mods={},
        avatar_bonuses={},
        round=1,
        defer_landed_hit_effects=True,
        chain_handler=SimpleNamespace(resolve=lambda *a, **kw: []),
    )
    session.status = StatusManager(session)
    eng = AbilityEngine(session)
    eng.st = session.status
    session.ability = eng
    return eng


async def _make_session(blade_a: dict, blade_b: dict, *, level: int = 100) -> BattleSession:
    """Create a real isolated BattleSession with zero disk/store writes."""
    s = await BattleSession.create(
        None,
        _FakeChannel(),
        _FakePlayer(101, blade_a["name"]),
        _FakePlayer(102, blade_b["name"]),
        copy.deepcopy(blade_a),
        copy.deepcopy(blade_b),
        payout=False,
        avatars_enabled=False,
        bey_level=level,
    )
    s.type_gimmicks.rng = lambda: 0.99
    s.hp["101"] = s.max_hp_per_player["101"] = 10000
    s.hp["102"] = s.max_hp_per_player["102"] = 10000
    s.stability_manager.stability["101"] = s.stability_manager.max["101"] = 1000
    s.stability_manager.stability["102"] = s.stability_manager.max["102"] = 1000
    s.stamina_manager.stamina["101"] = s.stamina_manager.max_stamina["101"] = 100
    s.stamina_manager.stamina["102"] = s.stamina_manager.max_stamina["102"] = 100
    return s


def _custom_multi_passive_blade() -> dict:
    return {
        "id": "BB991",
        "name": "Hydra Multi",
        "type": "Attack",
        "spin_direction": "Right",
        "stats": {"attack": 120, "defense": 100, "stamina": 100, "special": 120, "hp": 100},
        "special_move": {"name": "Three-Head Strike", "hits": 3, "damage_per_hit": 40, "total_damage": 120},
        "abilities": [
            {
                "name": "Iron Scales",
                "trigger": "on_attack_or_special",
                "passive_damage_reduction": 12,
                "knockout_chance_bonus": 0.15,
                "knockout_resistance_pct": 60,
                "burst_resistance_pct": 60,
                "shatter": 0.1,
                "rules": [
                    {"when": "passive", "do": [{"op": "critical_hit", "chance": 0.2, "dmg_mult": 1.6, "def_ignore": 0.4, "moves": ["attack"]}]},
                    {"when": "on_attack_or_special", "do": [{"op": "reduce_enemy_defense_pct", "value": 10}]},
                ],
            },
            {
                "name": "Twin Carapace",
                "trigger": "on_attack_or_special",
                "passive_damage_reduction": 8,
                "knockout_chance_bonus": 0.10,
                "knockout_resistance_pct": 50,
                "burst_resistance_pct": 50,
                "shatter": 0.05,
                "rules": [
                    {"when": "passive", "do": [{"op": "critical_hit", "chance": 0.3, "dmg_mult": 1.5, "def_ignore": 0.5, "moves": ["attack", "special"]}]},
                    {"when": "on_attack_or_special", "do": [{"op": "reduce_enemy_defense_pct", "value": 5}]},
                ],
            },
        ],
    }


def _generic_multihit_blade() -> dict:
    return {
        "id": "BB992",
        "name": "Arbitrary Hydra",
        "type": "Attack",
        "spin_direction": "Right",
        "stats": {"attack": 130, "defense": 100, "stamina": 100, "special": 120, "hp": 100},
        "special_move": {"name": "Tri-Fang", "hits": 3, "damage_per_hit": 40, "total_damage": 120},
        "abilities": [
            {
                "name": "Tri-Fang Volley",
                "trigger": "passive",
                "rules": [
                    {
                        "when": "passive",
                        "do": [
                            {
                                "op": "multi_hit_attack",
                                "hits": 3,
                                "hit_scales": [1.0, 0.75, 0.5],
                                "counter_mult": 1.5,
                                "label": "Tri-Fang Volley",
                                "sub_label": "Fang Echo",
                            }
                        ],
                    },
                    {
                        "when": "on_any_hit",
                        "do": [{"op": "add_counter", "name": "any_hit_mark", "amount": 1}],
                    },
                    {
                        "when": "passive",
                        "per_hit": True,
                        "do": [{"op": "add_counter", "name": "per_hit_mark", "amount": 1}],
                    },
                    {
                        "when": "passive",
                        "do": [{"op": "add_counter", "name": "once_mark", "amount": 1}],
                    },
                ],
            },
            {
                "name": "Echo Booster",
                "trigger": "passive",
                "rules": [
                    {
                        "when": "passive",
                        "do": [{"op": "multi_hit_attack", "hits": 1, "counter_mult": 2.0, "label": "Echo Booster"}],
                    }
                ],
            },
        ],
    }


class GeneticEngineUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self._store_patch = patch.object(DB, "USER_STORE", _MemStore())
        self._store_patch.start()
        self.addCleanup(self._store_patch.stop)

    def test_multi_passive_stacking_caps_and_gating(self):
        eng = _make_stub_engine()
        gen = eng.genetic
        blade = _custom_multi_passive_blade()

        # Both passive damage reductions accumulate (12 + 8)
        reds = gen.passive_damage_reductions("101", blade)
        self.assertEqual(reds, [("Iron Scales", 12.0), ("Twin Carapace", 8.0)])

        # AttackManager._apply_passive_reduction applies both without breaking
        fake_sess = SimpleNamespace(ability=eng)
        atk_mgr = AttackManager(fake_sess)
        logs: list[str] = []
        reduced, logs = atk_mgr._apply_passive_reduction("101", blade, 100, logs)
        self.assertEqual(reduced, 80)
        self.assertEqual(len(logs), 2)

        # Knockout chance bonuses stack cleanly
        ko_bonuses = gen.knockout_bonuses("101", blade)
        self.assertEqual(ko_bonuses, [("Iron Scales", 0.15), ("Twin Carapace", 0.10)])

        # Knockout resistance sums 60 + 50 -> clamped at MAX_KO_RESIST_PCT (90.0)
        ko_pct, ko_names = gen.knockout_resistance_pct("101", blade)
        self.assertEqual(ko_pct, MAX_KO_RESIST_PCT)
        self.assertEqual(ko_names, ["Iron Scales", "Twin Carapace"])

        df = DamageFilter(SimpleNamespace(hp={"101": 100, "102": 100}, ability=eng, stability_manager=None))
        ko_logs: list[str] = []
        surv = df._step4b_knockout_resist("101", blade, 100, ko_logs)
        self.assertEqual(surv, 10)
        self.assertTrue(any("90%" in line for line in ko_logs))

        # Burst resistance sums 60 + 50 -> clamped at MAX_BURST_RESIST_PCT (95.0)
        self.assertEqual(gen.burst_resistance_pct("101", blade), MAX_BURST_RESIST_PCT)
        self.assertEqual(GeneticEngine.static_burst_resistance_pct(blade), MAX_BURST_RESIST_PCT)
        stab = StabilityManager({"101": blade, "102": {"name": "Dummy"}}, {})
        stab.ability_engine = eng
        stab.stability["101"] = 100
        stab._apply("101", -100, action=True)
        # 95% burst resistance reduces -100 impact to -5 -> 95 remaining
        self.assertEqual(stab.stability["101"], 95)

        # Multiple shatter abilities & multiple critical_hit specs both surface
        shatters = gen.shatter_abilities("101", blade)
        self.assertEqual(len(shatters), 2)
        self.assertEqual(len(gen.critical_hit_specs("101", blade, MOVE_ATTACK)), 2)
        self.assertEqual(len(gen.critical_hit_specs("101", blade, MOVE_SPECIAL)), 1)
        self.assertEqual(len(GeneticEngine.static_critical_hit_specs(blade, MOVE_ATTACK)), 2)

        # ability_2_disabled disables Twin Carapace while keeping Iron Scales active
        eng.ability_2_disabled["101"] = True
        self.assertEqual(gen.passive_damage_reductions("101", blade), [("Iron Scales", 12.0)])
        self.assertEqual(gen.knockout_bonuses("101", blade), [("Iron Scales", 0.15)])
        self.assertEqual(gen.knockout_resistance_pct("101", blade)[0], 60.0)
        self.assertEqual(gen.burst_resistance_pct("101", blade), 60.0)
        self.assertEqual(len(gen.shatter_abilities("101", blade)), 1)
        self.assertEqual(len(gen.critical_hit_specs("101", blade, MOVE_ATTACK)), 1)

        # Silence disables all traits (including Radiant Valkyrie)
        eng.ability_2_disabled["101"] = False
        eng.st.silenced_turns["101"] = 2
        self.assertEqual(gen.passive_damage_reductions("101", blade), [])
        self.assertEqual(gen.knockout_bonuses("101", blade), [])
        self.assertEqual(gen.knockout_resistance_pct("101", blade), (0.0, []))
        self.assertEqual(gen.burst_resistance_pct("101", blade), 0.0)
        self.assertEqual(gen.shatter_abilities("101", blade), [])
        self.assertEqual(gen.critical_hit_specs("101", blade, MOVE_ATTACK), [])

        radiant = load_beys()["Radiant Valkyrie"]
        self.assertEqual(len(GeneticEngine.static_critical_hit_specs(radiant, MOVE_ATTACK)), 1)
        self.assertEqual(gen.critical_hit_specs("101", radiant, MOVE_ATTACK), [])

    def test_on_any_hit_and_per_hit_vs_unflagged_passive_once(self):
        eng = _make_stub_engine()
        blade = _generic_multihit_blade()
        enemy = {"name": "Dummy", "spin_direction": "Right", "stats": {}}
        eng.session.blades["101"] = blade
        eng.session.blades["102"] = enemy

        # Simulate 3 hits of a Special move via process_hit_proc(..., move=MOVE_SPECIAL) + apply
        for i in range(3):
            _, logs_p = eng.process_hit_proc("101", blade, "102", 40, move=MOVE_SPECIAL)
            _, _, logs_a = eng.apply(
                "101", "102", blade, enemy, MOVE_SPECIAL, "win", 40, 0,
                is_first_hit=(i == 0), is_last_hit=(i == 2),
            )
        # Deferred until landed damage commits: 0 before commit, full 3/3/1 after commit
        self.assertEqual(eng.counters.get(("101", "any_hit_mark")), None)
        eng.commit_landed_effects("101", 120, [])
        self.assertEqual(eng.counters.get(("101", "any_hit_mark")), 3)
        self.assertEqual(eng.counters.get(("101", "per_hit_mark")), 3)
        self.assertEqual(eng.counters.get(("101", "once_mark")), 1)

    def test_timed_genetic_windows_execute_and_expire(self):
        eng = _make_stub_engine()
        gen = eng.genetic
        blade = {
            "id": "BB993",
            "name": "Window Blade",
            "abilities": [
                {
                    "name": "Overdrive Burst",
                    "trigger": "on_special",
                    "rules": [
                        {
                            "when": "on_special",
                            "do": [
                                {"op": "multi_hit_attack", "hits": 2, "hit_scales": [1.0, 0.5], "turns": 2},
                                {"op": "critical_hit", "chance": 0.4, "dmg_mult": 1.8, "def_ignore": 0.5, "moves": ["attack"], "turns": 2},
                            ],
                        }
                    ],
                }
            ],
        }
        eng.session.blades["101"] = blade
        eng._fire("on_special", "101", "102", blade, MOVE_SPECIAL, "win", 100, 0, [])

        mh = gen.attack_multi_hit_cfg("101", blade)
        self.assertIsNotNone(mh)
        self.assertEqual(mh["hits"], 2)
        self.assertEqual(mh["hit_scales"], [1.0, 0.5])
        crits = gen.critical_hit_specs("101", blade, MOVE_ATTACK)
        self.assertEqual(len(crits), 1)
        self.assertAlmostEqual(crits[0]["chance"], 0.4)

        eng.tick_extras()
        self.assertIsNotNone(gen.attack_multi_hit_cfg("101", blade))
        self.assertEqual(len(gen.critical_hit_specs("101", blade, MOVE_ATTACK)), 1)

        eng.tick_extras()
        self.assertIsNone(gen.attack_multi_hit_cfg("101", blade))
        self.assertEqual(gen.critical_hit_specs("101", blade, MOVE_ATTACK), [])

    def test_boss_bladekit_and_boss_ai_crit_and_pierce_parity(self):
        beys = load_beys()
        for name, chance, def_ign in (
            ("Azeroth Veyrath", 0.05, 0.6),
            ("Radiant Valkyrie", 0.35, 0.3),
            ("ARGUS PRIME org", 0.35, 0.6),
        ):
            kit = BladeKit(beys[name])
            self.assertGreaterEqual(kit.crit_chance, chance)
            self.assertAlmostEqual(kit.crit_def_ignore, def_ign)

        janus_kit = BladeKit(beys["Janus Bahamut"])
        self.assertAlmostEqual(janus_kit.ignore_def, 0.5)

        # BossFight transfers BladeKit crit & pierce traits onto Fighter objects
        from cogs.battle.boss.boss_battle import BossFight
        rv = beys["Radiant Valkyrie"]
        jb = beys["Janus Bahamut"]
        f1 = boss_ai.Fighter("Radiant Valkyrie", 2500, 2500, 120, 100, 100)
        f2 = boss_ai.Fighter("Janus Bahamut", 2500, 2500, 120, 100, 100)
        bf = BossFight(
            _FakePlayer(1, "Host"),
            "drakos",
            _fighters={1: f1, 2: f2},
            _kits={1: BladeKit(rv), 2: janus_kit},
            _blades={1: rv, 2: jb},
        )
        self.assertAlmostEqual(bf.fighters[1].crit_chance, 0.35)
        self.assertAlmostEqual(bf.fighters[1].crit_def_ignore, 0.3)
        self.assertAlmostEqual(bf.fighters[2].passive_pierce, 0.5)

        atk_base = boss_ai.Fighter(
            "Attacker", hp=3000, max_hp=3000, attack=150, defense=100, stamina_stat=100, sp=10
        )
        atk_trait = boss_ai.Fighter(
            "Trait Attacker", hp=3000, max_hp=3000, attack=150, defense=100, stamina_stat=100, sp=10,
            crit_chance=0.5, crit_mult=1.5, crit_def_ignore=0.6, passive_pierce=0.5,
        )
        defender = boss_ai.Fighter(
            "Boss", hp=5000, max_hp=5000, attack=100, defense=160, stamina_stat=100, sp=10, is_boss=True
        )

        # simulate=True must be deterministic and must NEVER call random.random()
        with patch("random.random", side_effect=AssertionError("simulate=True called RNG")):
            res_plain = boss_ai.resolve(atk_base.clone(), defender.clone(), MOVE_ATTACK, MOVE_CHARGE, simulate=True)
            res_trait = boss_ai.resolve(atk_trait.clone(), defender.clone(), MOVE_ATTACK, MOVE_CHARGE, simulate=True)
        self.assertGreater(res_trait["dmg_to_b"], res_plain["dmg_to_b"])

        # simulate=False rolls live crits cleanly using Fighter's crit_chance / crit_mult / crit_def_ignore
        with patch("random.random", return_value=0.01):
            res_live = boss_ai.resolve(atk_trait.clone(), defender.clone(), MOVE_ATTACK, MOVE_CHARGE, simulate=False)
        self.assertGreater(res_live["dmg_to_b"], res_plain["dmg_to_b"])


class GeneticEngineSessionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._store_patch = patch.object(DB, "USER_STORE", _MemStore())
        self._store_patch.start()
        self.addCleanup(self._store_patch.stop)

    async def test_generic_multihit_attack_and_counter_stacking_without_hardcoding(self):
        blade = _generic_multihit_blade()
        dummy = {
            "id": "BB999",
            "name": "Target Dummy",
            "type": "Defense",
            "spin_direction": "Right",
            "stats": {"attack": 90, "defense": 100, "stamina": 100, "special": 90, "hp": 100},
            "special_move": {"name": "Guard", "hits": 1, "damage_per_hit": 90, "total_damage": 90},
            "abilities": [],
        }

        s = await _make_session(blade, dummy)
        s.moves = {"101": MOVE_ATTACK, "102": MOVE_CHARGE}
        with patch("random.random", return_value=0.99):
            await s._BattleSession__resolve_round_body()

        self.assertEqual(s.ability.counters.get(("101", "any_hit_mark")), 3)
        self.assertEqual(s.ability.counters.get(("101", "per_hit_mark")), 3)
        self.assertEqual(s.ability.counters.get(("101", "once_mark")), 1)

        # Defense counter multiplier stacks across both abilities (1.5 * 2.0 = 3.0)
        cfg = s.ability.genetic.counter_multi_hit_cfg("101", blade)
        self.assertIsNotNone(cfg)
        self.assertAlmostEqual(cfg["counter_mult"], 3.0)

        s_def = await _make_session(blade, dummy)
        s_def.moves = {"101": MOVE_ATTACK, "102": MOVE_DEFENSE}
        with patch("random.random", return_value=0.99):
            await s_def._BattleSession__resolve_round_body()
        self.assertLess(s_def.hp["101"], 10000)

    async def test_cerberus_real_session_defer_landed_hits_and_dodge_gating(self):
        beys = load_beys()
        cerb = beys["Cerberus"]
        dummy = beys["Victory Valkyrie"]

        # Unblocked 3-hit Attack grants all 3 Killing Frenzy Obsession stacks
        s = await _make_session(cerb, dummy)
        s.ability.unleash_hound_active["101"] = True
        s.moves = {"101": MOVE_ATTACK, "102": MOVE_CHARGE}
        with patch("random.random", return_value=0.99):
            await s._BattleSession__resolve_round_body()
        self.assertFalse(s.defer_landed_hit_effects)
        self.assertEqual(s.ability.obsession_stacks.get("101", 0), 3)

        # When every hit is dodged, 0 Obsession stacks are granted
        from cogs.avatar.avatar_engine import NULL_BONUSES
        from dataclasses import replace

        s_dodge = await _make_session(cerb, dummy)
        s_dodge.ability.unleash_hound_active["101"] = True
        s_dodge.avatar_bonuses["102"] = replace(NULL_BONUSES, dodge_chance=1.0)
        s_dodge.type_gimmicks.rng = lambda: 0.0
        s_dodge.moves = {"101": MOVE_ATTACK, "102": MOVE_CHARGE}
        with patch("random.random", return_value=0.0):
            await s_dodge._BattleSession__resolve_round_body()
        self.assertEqual(s_dodge.ability.obsession_stacks.get("101", 0), 0)

    async def test_unflagged_passive_round_once_on_aetherion_and_diabolos(self):
        beys = load_beys()
        aether = copy.deepcopy(beys["Aetherion Drakos org"])
        diab = copy.deepcopy(beys["Master Diabolos"])
        mh_foe = _generic_multihit_blade()

        # Give Aetherion Drakos & Master Diabolos multi-hit Attack temporarily to prove
        # their unflagged passive / on_any_win rules only fire ONCE per move, not 3x.
        mh_rule = {"when": "passive", "do": [{"op": "multi_hit_attack", "hits": 3, "hit_scales": [1.0, 0.8, 0.8]}]}
        aether["abilities"][0]["rules"].append(mh_rule)
        diab["abilities"][0]["rules"].append(mh_rule)

        s1 = await _make_session(aether, mh_foe)
        s1.moves = {"101": MOVE_ATTACK, "102": MOVE_CHARGE}
        with patch("random.random", return_value=0.99):
            await s1._BattleSession__resolve_round_body()
        self.assertEqual(s1.ability.counters.get(("101", "stars")), 1)

        s2 = await _make_session(diab, mh_foe)
        s2.moves = {"101": MOVE_ATTACK, "102": MOVE_CHARGE}
        with patch("random.random", return_value=0.99):
            await s2._BattleSession__resolve_round_body()
        self.assertEqual(s2.ability.counters.get(("101", "master")), 1)

    async def test_victory_valkyrie_x_rolls_crit_chance_bonus_on_hits_2_to_n(self):
        beys = load_beys()
        vvx = beys["Victory Valkyrie X"]
        dummy = beys["Janus Bahamut"]

        # Baseline: all rolls miss (0.99)
        s_miss = await _make_session(vvx, dummy)
        with patch("random.random", return_value=0.99):
            dmg_miss, _ = s_miss.attack_manager._resolve_special(
                "101", "102", MOVE_SPECIAL, s_miss.blades["101"], s_miss.blades["102"], []
            )
        self.assertFalse(s_miss.ability.pending_critical_rewards.get("101", False))

        # Hit 1 misses crit (0.99 >= 0.35), while hit 2..16 roll 0.05 (< 0.35):
        # crit_chance_bonus still rolls on hits 2..N and sets pending_critical_rewards.
        s_hit2 = await _make_session(vvx, dummy)
        rolls = iter([0.99] + [0.05] * 32)
        with patch("random.random", side_effect=lambda: next(rolls, 0.05)):
            dmg_crit2, _ = s_hit2.attack_manager._resolve_special(
                "101", "102", MOVE_SPECIAL, s_hit2.blades["101"], s_hit2.blades["102"], []
            )
        self.assertTrue(s_hit2.ability.pending_critical_rewards.get("101", False))
        self.assertGreater(dmg_crit2, dmg_miss)


if __name__ == "__main__":
    unittest.main()
