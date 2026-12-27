"""New combat contract, including real round and boss-resolver integration."""
import asyncio
import copy
import unittest
from unittest.mock import patch, AsyncMock
from dataclasses import replace
from types import SimpleNamespace

from cogs.battle.type_gimmicks import TypeGimmickEngine, base_damage, hp_damage
from cogs.battle.damage_rules import calc_damage, resolve_special
from cogs.battle.stamina_manager import StaminaManager, max_stamina_for
from cogs.battle.purification import effective_stats
from cogs.battle.boss import boss_ai
from tools.sim_tactical_pvp import build, P, E

async def turn(s, a, b):
    before = len(s.channel.sent)
    s.moves = {P: a, E: b}
    with patch('random.random', return_value=.99):
        # Call the body directly so failures propagate with their traceback.
        await s._BattleSession__resolve_round_body()
    return s.channel.sent[before:]


class FormulaTests(unittest.TestCase):
    def test_formula_equal_high_low_and_zero_defense(self):
        for attack, defense in ((300, 300), (400, 50), (50, 400), (300, 0), (300, .01)):
            with self.subTest(attack=attack, defense=defense):
                expected = ((50 * 100 * attack / max(1, defense)) / 50) + 2
                self.assertAlmostEqual(base_damage(100, 100, attack, defense), expected)
        self.assertEqual(base_damage(100, 100, 300, 300), 102)
        self.assertEqual(hp_damage(base_damage(1, 100, 300, 300)), 42)
        self.assertEqual(hp_damage(172.9), 172)

    def test_calc_uses_formula_without_old_shield_gate(self):
        result = calc_damage('attack', {'attack': 300, 'level': 100}, {'defense': 300}, {}, 'attack')
        self.assertEqual(result, (102, 0, 'mirror', False))

    def test_stat_conversion(self):
        for stat in (100, 200, 400, 0, 1200):
            blades = {'p': {'stats': {'stamina': stat}}}
            sm = StaminaManager(blades)
            self.assertEqual(sm.stamina['p'], min(stat / 20, max_stamina_for(stat)))
            self.assertEqual(sm.cap_for('p'), max_stamina_for(stat))

    def test_type_cost_composes_with_abilities(self):
        blade = {'stats': {'stamina': 200}, 'button_profile': {'special': {'stamina_cost': 5}}}
        normal = StaminaManager({'p': blade})
        blade = dict(blade, type='Stamina')
        stamina = StaminaManager({'p': blade})
        self.assertEqual(stamina.cost_for('p', 'special'), 4)
        stamina.drain_reduction['p'] = .25
        normal.drain_reduction['p'] = .25
        self.assertAlmostEqual(stamina.cost_for('p', 'special'), normal.cost_for('p', 'special') * .8)

    def test_gimmick_action_eligibility(self):
        for t, gimmick, valid in (('Attack', 'critical_strike', 'attack'), ('Defense', 'kinetic_counter', 'defense'), ('Stamina', 'overdrive', 'stamina')):
            for action in ('attack', 'defense', 'stamina', 'charge', 'special', 'counter', 'burn'):
                engine = TypeGimmickEngine({'p': t}, rng=lambda: 0)
                engine.begin_round({'p': action})
                self.assertEqual(getattr(engine.states['p'], gimmick + '_active'), action == valid)

    def test_five_percent_boundary_and_suppression(self):
        for roll, expected in ((.049999, True), (.05, False), (.99, False)):
            engine = TypeGimmickEngine({'p': 'Attack'}, rng=lambda: roll)
            engine.begin_round({'p': 'attack'})
            self.assertEqual(engine.states['p'].critical_strike_active, expected)
        engine.forced.add(('p', 'critical_strike'))
        engine.suppressed.add(('p', 'critical_strike'))
        engine.begin_round({'p': 'attack'})
        self.assertFalse(engine.states['p'].critical_strike_active)

    def test_kinetic_and_true_damage_contract(self):
        engine = TypeGimmickEngine({'a': 'Attack', 'd': 'Defense'}, rng=lambda: 0)
        engine.begin_round({'a': 'charge', 'd': 'defense'})
        self.assertEqual(engine.mitigate('a', 'd', 'attack', 200), 0)
        self.assertAlmostEqual(engine.mitigate('a', 'd', 'special', 200), 120.4)
        self.assertEqual(engine.mitigate('a', 'd', 'attack', 200, true_damage=True), 200)
        engine.begin_round({'a': 'attack', 'd': 'defense'})
        self.assertEqual(engine.critical('a', 'attack', 100, []), 200)
        self.assertEqual(engine.mitigate('a', 'd', 'attack', 200), 172)
        self.assertEqual(engine.critical('a', 'special', 100, []), 100)


class RealRounds(unittest.IsolatedAsyncioTestCase):
    def session(self, a='Attack', b='Defense'):
        s = build(blade_type=a, enemy_type=b)
        for key in (P, E):
            s._prefetch[key] = {'profile': {'wins': 0, 'losses': 0, 'coins': 0, 'xp': 0}}
            s.stamina_manager.max_stamina[key] = 20
            s.stamina_manager.stamina[key] = 20
            s.bey_levels[key] = 100
            s.blades[key]['stats'].update(attack=300, defense=300, stamina=200)
        return s

    async def test_attack_passive_current_buffs_and_debuffs(self):
        s = self.session()
        self.assertAlmostEqual(effective_stats(s, P)['attack'], 330)
        s.status.add_buff(P, 'attack', 40, 3)
        s.status.add_buff(E, 'defense', -50, 3)
        self.assertAlmostEqual(effective_stats(s, P)['attack'], 374)
        self.assertEqual(effective_stats(s, E)['defense'], 250)
        before = s.hp[E]
        await turn(s, 'attack', 'charge')
        self.assertLess(s.hp[E], before)
        # Stored data is still the base data, never the boosted values.
        self.assertEqual(s.blades[P]['stats']['attack'], 300)

    async def test_crit_doubles_real_attack(self):
        normal, critical = self.session('Attack', 'Unknown'), self.session('Attack', 'Unknown')
        critical.type_gimmicks.forced.add((P, 'critical_strike'))
        n, c = normal.hp[E], critical.hp[E]
        await turn(normal, 'attack', 'charge')
        await turn(critical, 'attack', 'charge')
        self.assertLessEqual(abs((c - critical.hp[E]) - 2 * (n - normal.hp[E])), 1)

    async def test_exclusive_critical_hit_eligibility_and_mechanics(self):
        import copy
        import json
        from pathlib import Path
        from unittest.mock import patch
        from cogs.battle.constants import WINNING_BONUS_MULT
        from cogs.battle.boss import argus as ag
        from cogs.battle.boss.boss_copy import roll_copy, to_blade as boss_copy_to_blade
        from tools.sim_battle_ticks import BattleSession, FakeChannel, FakePlayer, get_beyblade

        root = Path(__file__).resolve().parents[1] / "beys"
        bloody_longinus = json.loads((root / "bloody_longinus.json").read_text(encoding="utf-8"))
        azeroth_veyrath = json.loads((root / "azeroth_veyrath.json").read_text(encoding="utf-8"))
        argus_prime_org = json.loads((root / "argus_prime_org.json").read_text(encoding="utf-8"))
        argus_boss_copy = boss_copy_to_blade(roll_copy(ag.ARGUS, forced_grade="Perfect"), ag.ARGUS)

        def make_session(p_blade, e_type="Defense"):
            p_copy = copy.deepcopy(p_blade)
            p_copy["stats"] = dict(p_copy.get("stats") or {}, hp=500)
            foe = copy.deepcopy(get_beyblade("Void Longinus"))
            foe["name"], foe["type"], foe["abilities"] = "Target", e_type, []
            foe.pop("id", None)
            foe["stats"].update(hp=500, attack=300, defense=300, stamina=200)
            s = BattleSession(
                None, FakeChannel(), FakePlayer(int(P), "A"),
                FakePlayer(int(E), "B"), p_copy, foe, payout=False,
            )
            for key in (P, E):
                s._prefetch[key] = {"profile": {"wins": 0, "losses": 0, "coins": 0, "xp": 0}}
                s.stamina_manager.max_stamina[key] = 20
                s.stamina_manager.stamina[key] = 20
                s.bey_levels[key] = 100
            s.special_stats[P] = p_blade["stats"].get("special", p_blade["stats"].get("attack", 100))
            return s

        # 1. Non-eligible Beyblades NEVER trigger Critical Hit (Attack or Special)
        for btype in ("Defense", "Stamina", "Balance", "Unknown"):
            s_atk = self.session(btype, "Unknown")
            s_atk.type_gimmicks.rng = lambda: 0.0
            before = s_atk.hp[E]
            s_atk.moves = {P: "attack", E: "charge"}
            await s_atk._BattleSession__resolve_round_body()
            eff_p = effective_stats(s_atk, P)
            self.assertEqual(
                before - s_atk.hp[E],
                hp_damage(base_damage(100, 100, eff_p["attack"], 300) * WINNING_BONUS_MULT),
            )
            sent_text = " ".join(str(m["embed"].to_dict() if isinstance(m, dict) and m.get("embed") else m) for m in s_atk.channel.sent)
            self.assertNotIn("Critical Hit!", sent_text)

            s_sp = self.session(btype, "Unknown")
            s_sp.blades[P]["special_move"] = {"hits": 1, "damage_per_hit": 200}
            s_sp.special_stats[P] = s_sp.blades[P]["stats"]["special"]
            s_sp.stamina_manager.gauge[P] = 150
            s_sp.type_gimmicks.rng = lambda: 0.0
            before_sp = s_sp.hp[E]
            s_sp.moves = {P: "special", E: "charge"}
            await s_sp._BattleSession__resolve_round_body()
            self.assertEqual(before_sp - s_sp.hp[E], 200)

        # Generic Attack Bey still keeps its own Critical Strike gimmick, never Critical Hit
        s_gen_atk = self.session("Attack", "Unknown")
        rolls = iter([0.99, 0.0])  # gimmick Critical Strike misses, Attack Critical Hit would roll 0.0
        s_gen_atk.type_gimmicks.rng = lambda: next(rolls)
        before_ga = s_gen_atk.hp[E]
        s_gen_atk.moves = {P: "attack", E: "charge"}
        await s_gen_atk._BattleSession__resolve_round_body()
        self.assertEqual(
            before_ga - s_gen_atk.hp[E],
            hp_damage(base_damage(100, 100, effective_stats(s_gen_atk, P)["attack"], 300) * WINNING_BONUS_MULT),
        )

        # 2. Bloody Longinus (BB001): Special ONLY (no Critical Hit on Attack)
        s_bl_atk = make_session(bloody_longinus, "Unknown")
        eff_bl = effective_stats(s_bl_atk, P)
        rolls = iter([0.99, 0.0])  # suppress Attack Critical Strike; roll 0.0 for Critical Hit
        s_bl_atk.type_gimmicks.rng = lambda: next(rolls)
        before_bl_a = s_bl_atk.hp[E]
        s_bl_atk.moves = {P: "attack", E: "charge"}
        with patch("cogs.abilities.ability_engine.random.random", return_value=0.99):
            await s_bl_atk._BattleSession__resolve_round_body()
        sent_bl_a = " ".join(str(m["embed"].to_dict() if isinstance(m, dict) and m.get("embed") else m) for m in s_bl_atk.channel.sent)
        self.assertNotIn("Critical Hit!", sent_bl_a)
        self.assertEqual(
            before_bl_a - s_bl_atk.hp[E],
            hp_damage(base_damage(100, 100, eff_bl["attack"], 300) * WINNING_BONUS_MULT),
        )

        # Bloody Longinus Special: 5% boundary + Defense passive 60% pierce
        for roll, expect_crit in ((0.049999, True), (0.05, False)):
            s_bl_sp = make_session(bloody_longinus, "Defense")
            s_bl_sp.stamina_manager.gauge[P] = 150
            s_bl_sp.type_gimmicks.rng = lambda r=roll: r
            before_bl_s = s_bl_sp.hp[E]
            s_bl_sp.moves = {P: "special", E: "charge"}
            with patch("cogs.abilities.ability_engine.random.random", return_value=0.99):
                await s_bl_sp._BattleSession__resolve_round_body()
            base_sp = 200
            if expect_crit:
                expected_sp = hp_damage(base_sp * 1.5 * (1 - 0.14 * 0.40))
            else:
                expected_sp = hp_damage(base_sp * (1 - 0.14))
            self.assertEqual(before_bl_s - s_bl_sp.hp[E], expected_sp, f"Bloody Longinus Special @ roll={roll}")

        # Bloody Longinus 4-stack Awakened Dragon Scream uses x2.0 + 50% pierce and does NOT stack Critical Hit
        s_bl_4 = make_session(bloody_longinus, "Defense")
        s_bl_4.ability.counters[(P, "squall")] = 4
        s_bl_4.stamina_manager.gauge[P] = 150
        s_bl_4.type_gimmicks.rng = lambda: 0.01
        before_bl_4 = s_bl_4.hp[E]
        s_bl_4.moves = {P: "special", E: "charge"}
        with patch("cogs.abilities.ability_engine.random.random", return_value=0.99):
            await s_bl_4._BattleSession__resolve_round_body()
        self.assertEqual(before_bl_4 - s_bl_4.hp[E], hp_damage(400 * 2.0 * (1 - 0.14 * 0.50)))
        sent_bl_4 = " ".join(str(m["embed"].to_dict() if isinstance(m, dict) and m.get("embed") else m) for m in s_bl_4.channel.sent)
        self.assertNotIn("ignores **60% Defense**", sent_bl_4)

        # 3. Azeroth Veyrath (BB041), ARGUS PRIME org (BB166), and Argus Boss Copy (ARGUS PRIME):
        # FULL eligibility on Attack and Special. Argus Org starts round one
        # with one Eye (15%); ordinary Argus copies and Azeroth remain 5%.
        for label, b_def in (
            ("Azeroth Veyrath", azeroth_veyrath),
            ("ARGUS PRIME org", argus_prime_org),
            ("ARGUS PRIME copy", argus_boss_copy),
        ):
            chance = .15 if label == "ARGUS PRIME org" else .05
            atk_dmgs = {}
            for crit_roll, expect_crit in ((chance - .000001, True), (chance, False)):
                s_full_a = make_session(b_def, "Defense")
                roll_seq = iter([0.99, crit_roll])
                s_full_a.type_gimmicks.rng = lambda it=roll_seq: next(it)
                before_fa = s_full_a.hp[E]
                s_full_a.moves = {P: "attack", E: "charge"}
                with patch("cogs.abilities.ability_engine.random.random", return_value=0.99):
                    await s_full_a._BattleSession__resolve_round_body()
                dmg_fa = before_fa - s_full_a.hp[E]
                atk_dmgs[expect_crit] = dmg_fa
                sent_fa = " ".join(str(m["embed"].to_dict() if isinstance(m, dict) and m.get("embed") else m) for m in s_full_a.channel.sent)
                if expect_crit:
                    self.assertIn("Critical Hit!", sent_fa, f"{label} Attack should trigger Critical Hit at {crit_roll}")
                else:
                    self.assertNotIn("Critical Hit!", sent_fa, f"{label} Attack should NOT trigger Critical Hit at {crit_roll}")
            self.assertGreater(atk_dmgs[True], atk_dmgs[False], f"{label} Attack Critical Hit must deal more damage")

            sp_dmgs = {}
            for crit_roll, expect_crit in ((chance - .000001, True), (chance, False)):
                s_full_s = make_session(b_def, "Defense")
                s_full_s.stamina_manager.gauge[P] = 150
                s_full_s.type_gimmicks.rng = lambda r=crit_roll: r
                before_fs = s_full_s.hp[E]
                s_full_s.moves = {P: "special", E: "charge"}
                with patch("cogs.abilities.ability_engine.random.random", return_value=0.99):
                    await s_full_s._BattleSession__resolve_round_body()
                sp_dmgs[expect_crit] = before_fs - s_full_s.hp[E]
                sent_fs = " ".join(str(m["embed"].to_dict() if isinstance(m, dict) and m.get("embed") else m) for m in s_full_s.channel.sent)
                if expect_crit:
                    self.assertIn("Critical Hit!", sent_fs, f"{label} Special should trigger Critical Hit at {crit_roll}")
                else:
                    self.assertNotIn("Critical Hit!", sent_fs, f"{label} Special should NOT trigger Critical Hit at {crit_roll}")
            self.assertGreater(sp_dmgs[True], sp_dmgs[False], f"{label} Special Critical Hit must deal more damage")

        # Azeroth's legacy fractional special pierce must affect Defense mitigation.
        s_pierced = make_session(azeroth_veyrath, "Defense")
        s_plain = make_session(azeroth_veyrath, "Defense")
        s_plain.blades[P]["special_move"].pop("ignore_def_pct", None)
        pierce_results = []
        pierce_logs = []
        for s_pierce in (s_pierced, s_plain):
            s_pierce.stamina_manager.gauge[P] = 150
            s_pierce.type_gimmicks.rng = lambda: 0.99
            before = s_pierce.hp[E]
            s_pierce.moves = {P: "special", E: "defense"}
            with patch("cogs.abilities.ability_engine.random.random", return_value=0.99):
                await s_pierce._BattleSession__resolve_round_body()
            pierce_results.append(before - s_pierce.hp[E])
            pierce_logs.append(" ".join(str(m["embed"].to_dict() if isinstance(m, dict) and m.get("embed") else m)
                                        for m in s_pierce.channel.sent))
        self.assertGreater(
            pierce_results[0], pierce_results[1],
            f"pierce results={pierce_results}; logs={pierce_logs}; "
            f"type={s_pierced.type_gimmicks.types.get(E)}; "
            f"special={s_pierced.blades[P].get('special_move')}",
        )
        self.assertIn("40%", pierce_logs[0])
        self.assertIn("36%", pierce_logs[0])

        # At 10 Conquest stacks, Critical Strike and Critical Hit each get
        # their 65% chance. A Critical Strike must not cancel the separate Hit roll.
        async def dual_crit_attack(rolls, critical_hit_roll):
            s_dual = make_session(azeroth_veyrath, "Defense")
            s_dual.ability.counters[(P, "Imperial Conquest_stacks")] = 10
            roll_iter = iter(rolls)
            s_dual.type_gimmicks.rng = lambda it=roll_iter: next(it, 0.99)
            before = s_dual.hp[E]
            s_dual.moves = {P: "attack", E: "charge"}
            with patch("cogs.abilities.ability_engine.random.random", return_value=critical_hit_roll):
                await s_dual._BattleSession__resolve_round_body()
            rendered = " ".join(str(m["embed"].to_dict() if isinstance(m, dict) and m.get("embed") else m)
                                for m in s_dual.channel.sent)
            return before - s_dual.hp[E], rendered

        strike_only_damage, strike_only_log = await dual_crit_attack([0.01, 0.99], 0.99)
        both_crit_damage, both_crit_log = await dual_crit_attack([0.01, 0.99], 0.01)
        self.assertNotIn("Critical Hit!", strike_only_log)
        self.assertIn("Critical Hit!", both_crit_log)
        self.assertGreater(both_crit_damage, strike_only_damage)

        # Argus Org's Critical Strike uses its actual Eye count on Attack,
        # including after a round spent charging rather than dealing damage.
        for roll, expect_crit in ((.149999, True), (.150001, False)):
            s_argus = make_session(argus_prime_org, "Defense")
            rolls = iter([roll, .99])
            s_argus.type_gimmicks.rng = lambda: next(rolls)
            s_argus.moves = {P: "attack", E: "charge"}
            await s_argus._BattleSession__resolve_round_body()
            sent = " ".join(str(m["embed"].to_dict() if isinstance(m, dict) and m.get("embed") else m)
                            for m in s_argus.channel.sent)
            self.assertEqual("Critical Strike" in sent and "damage ×2" in sent, expect_crit)
        s_argus = make_session(argus_prime_org, "Defense")
        s_argus.moves = {P: "charge", E: "charge"}
        await s_argus._BattleSession__resolve_round_body()
        self.assertEqual(s_argus.ability.counters[P, "argus_eyes"], 1)

        # Azeroth Attack Critical Hit vs Defense counter keeps defender's full defense for counter-damage
        s_cnt = make_session(azeroth_veyrath, "Defense")
        s_cnt_plain = make_session(azeroth_veyrath, "Defense")
        rolls_cnt = iter([0.99, 0.99, 0.01])
        rolls_pln = iter([0.99, 0.99, 0.99])
        s_cnt.type_gimmicks.rng = lambda: next(rolls_cnt, 0.99)
        s_cnt_plain.type_gimmicks.rng = lambda: next(rolls_pln, 0.99)
        before_p_cnt, before_p_pln = s_cnt.hp[P], s_cnt_plain.hp[P]
        s_cnt.moves = {P: "attack", E: "defense"}
        s_cnt_plain.moves = {P: "attack", E: "defense"}
        with patch("cogs.abilities.ability_engine.random.random", return_value=0.99):
            await s_cnt._BattleSession__resolve_round_body()
            await s_cnt_plain._BattleSession__resolve_round_body()
        self.assertEqual(before_p_cnt - s_cnt.hp[P], before_p_pln - s_cnt_plain.hp[P])

        # Obsidian Barrier (negate_crit) blocks BOTH the 150% multiplier AND 60% defense ignore on Critical Hit
        for mv in ("attack", "special"):
            s_neg = make_session(azeroth_veyrath, "Defense")
            s_base = make_session(azeroth_veyrath, "Defense")
            for sess in (s_neg, s_base):
                sm_mgr = getattr(sess, "skills_manager", None) or getattr(sess, "original_generation", None)
                if sm_mgr is None:
                    from cogs.battle.battle_skills import BattleSkillManager
                    sm_mgr = BattleSkillManager(sess)
                    sess.skills_manager = sm_mgr
                sm_mgr.put(E, "obsidian_barrier", 2, negate_crit=True, pct=0.0)
            if mv == "special":
                s_neg.stamina_manager.gauge[P] = 150
                s_base.stamina_manager.gauge[P] = 150
                s_neg.type_gimmicks.rng = lambda: 0.01
                s_base.type_gimmicks.rng = lambda: 0.99
            else:
                r_neg = iter([0.99, 0.01])
                r_base = iter([0.99, 0.99])
                s_neg.type_gimmicks.rng = lambda it=r_neg: next(it, 0.99)
                s_base.type_gimmicks.rng = lambda it=r_base: next(it, 0.99)
            before_n, before_b = s_neg.hp[E], s_base.hp[E]
            s_neg.moves = {P: mv, E: "charge"}
            s_base.moves = {P: mv, E: "charge"}
            with patch("cogs.abilities.ability_engine.random.random", return_value=0.99):
                await s_neg._BattleSession__resolve_round_body()
                await s_base._BattleSession__resolve_round_body()
            self.assertEqual(before_n - s_neg.hp[E], before_b - s_base.hp[E], f"Obsidian Barrier leaked Critical Hit on {mv}")

        # AttackManager without pre-init _active_crit_hits attribute handles _resolve_special cleanly
        s_stub = make_session(bloody_longinus, "Defense")
        delattr(s_stub.attack_manager, "_active_crit_hits")
        s_stub.stamina_manager.gauge[P] = 150
        s_stub.type_gimmicks.rng = lambda: 0.01
        with patch("cogs.abilities.ability_engine.random.random", return_value=0.99):
            dmg_stub, _logs = s_stub.attack_manager._resolve_special(
                P, E, "special", s_stub.blades[P], s_stub.blades[E], []
            )
        self.assertGreater(dmg_stub, 200)

    async def test_radiant_valkyrie_passive_buff_defense_ignore_and_crit_hit(self):
        import copy
        import json
        import math
        from pathlib import Path
        from unittest.mock import patch
        from cogs.battle.constants import WINNING_BONUS_MULT
        from tools.sim_battle_ticks import BattleSession, FakeChannel, FakePlayer, get_beyblade

        root = Path(__file__).resolve().parents[1] / "beys"
        rv = json.loads((root / "radiant_valkyrie.json").read_text(encoding="utf-8"))

        def make_rv(e_type="Defense", e_def=300):
            p_copy = copy.deepcopy(rv)
            p_copy["stats"] = dict(p_copy["stats"], hp=500)
            foe = copy.deepcopy(get_beyblade("Void Longinus"))
            foe["name"], foe["type"], foe["abilities"] = "Target", e_type, []
            foe.pop("id", None)
            foe["stats"].update(hp=500, attack=300, defense=e_def, stamina=200)
            s = BattleSession(
                None, FakeChannel(), FakePlayer(int(P), "A"),
                FakePlayer(int(E), "B"), p_copy, foe, payout=False,
            )
            for key in (P, E):
                s._prefetch[key] = {"profile": {"wins": 0, "losses": 0, "coins": 0, "xp": 0}}
                s.stamina_manager.max_stamina[key] = 20
                s.stamina_manager.stamina[key] = 20
                s.bey_levels[key] = 100
            s.special_stats[P] = rv["stats"]["special"]
            return s

        # 1. Permanent +20% dmg_amp + 15% passive Defense Ignore on Attack, and 35% Crit Hit (150% dmg + 30% DEF ignore)
        s0 = make_rv("Defense", 300)
        self.assertAlmostEqual(s0.status.get_dmg_amp(P), 0.20)
        self.assertAlmostEqual(s0.ability.pierce_pct(P, s0.blades[P]), 15.0)

        for roll, expect_crit in ((0.349999, True), (0.35, False)):
            s_a = make_rv("Defense", 300)
            eff_p = effective_stats(s_a, P)
            r_it = iter([0.99, roll])  # skip Critical Strike gimmick, test 35% boundary
            s_a.type_gimmicks.rng = lambda it=r_it: next(it, 0.99)
            before = s_a.hp[E]
            s_a.moves = {P: "attack", E: "charge"}
            with patch("cogs.abilities.ability_engine.random.random", return_value=0.99):
                await s_a._BattleSession__resolve_round_body()
            dmg = before - s_a.hp[E]

            # 15% passive pierce toward neutral (= max(1, min(300, ATK)))
            neutral = max(1, min(300, max(1, eff_p["attack"])))
            def_after_15 = 300 - (300 - neutral) * 0.15
            def_eff = max(1.0, def_after_15 * 0.70) if expect_crit else def_after_15
            raw = base_damage(100, 100, eff_p["attack"], def_eff) * WINNING_BONUS_MULT
            amp_raw = raw + math.ceil(raw * 0.20)
            rush = math.ceil(eff_p["attack"] * (0.13 + 0.08))
            after_rush = amp_raw + rush
            if expect_crit:
                expected = hp_damage(after_rush * 1.50 * (1 - 0.14 * 0.70))
            else:
                expected = hp_damage(after_rush * (1 - 0.14))
            self.assertEqual(dmg, expected, f"Radiant Valkyrie Attack @ roll={roll}")
            sent_a = " ".join(str(m["embed"].to_dict() if isinstance(m, dict) and m.get("embed") else m) for m in s_a.channel.sent)
            if expect_crit:
                self.assertIn("150% damage", sent_a)
                self.assertIn("30% Defense", sent_a)
            else:
                self.assertNotIn("Critical Hit!", sent_a)

        # 2. Special move: 15% Defense Ignore passive + +20% permanent dmg_amp + Silver Flame Awakening (+11%)
        #    and 35% Crit Hit (+30% DEF ignore -> 45% total Special pierce, x1.50 dmg)
        for roll, expect_crit in ((0.349999, True), (0.35, False)):
            s_sp = make_rv("Defense", 300)
            eff_sp = effective_stats(s_sp, P)
            s_sp.stamina_manager.gauge[P] = 150
            s_sp.type_gimmicks.rng = lambda r=roll: r
            before_sp = s_sp.hp[E]
            s_sp.moves = {P: "special", E: "charge"}
            with patch("cogs.abilities.ability_engine.random.random", return_value=0.99):
                await s_sp._BattleSession__resolve_round_body()
            dmg_sp = before_sp - s_sp.hp[E]
            base_sp = 170 + math.ceil(170 * 0.20) + round(eff_sp["attack"] * 0.52)
            pierce_pct = 45 if expect_crit else 15
            if expect_crit:
                expected_sp = hp_damage(base_sp * 1.50 * (1 - 0.14 * (1 - pierce_pct / 100)))
            else:
                expected_sp = hp_damage(base_sp * (1 - 0.14 * (1 - pierce_pct / 100)))
            self.assertEqual(dmg_sp, expected_sp, f"Radiant Valkyrie Special @ roll={roll}")
            # Silver Flame adds +11% timed dmg_amp on top of permanent +20%
            self.assertAlmostEqual(s_sp.status.get_dmg_amp(P), 0.31, places=4)
            self.assertEqual(s_sp.blades[P]["name"], "Radiant Valkyrie: Silver Flame")

        # 3. Silver Flame expiry preserves permanent +20% dmg_amp AND Silver Flame form still retains 35% Critical Hit
        s_sf = make_rv("Defense", 300)
        s_sf.stamina_manager.gauge[P] = 150
        s_sf.type_gimmicks.rng = lambda: 0.99
        s_sf.moves = {P: "special", E: "charge"}
        with patch("cogs.abilities.ability_engine.random.random", return_value=0.99):
            await s_sf._BattleSession__resolve_round_body()
        # Next round while evolved to "Radiant Valkyrie: Silver Flame" -> 35% Critical Hit still triggers
        s_sf.stamina_manager.gauge[P] = 0
        s_sf.type_gimmicks.rng = lambda it=iter([0.99, 0.25]): next(it, 0.99)
        s_sf.moves = {P: "attack", E: "charge"}
        with patch("cogs.abilities.ability_engine.random.random", return_value=0.99):
            await s_sf._BattleSession__resolve_round_body()
        sent_sf = " ".join(str(m["embed"].to_dict() if isinstance(m, dict) and m.get("embed") else m) for m in s_sf.channel.sent)
        self.assertIn("Radiant Valkyrie: Silver Flame deals **150% damage** and ignores **30% Defense**", sent_sf)
        # Advance remaining Silver Flame turns and verify permanent +20% dmg_amp survives
        s_sf.ability.tick_dmg_amps()
        s_sf.ability.tick_dmg_amps()
        self.assertAlmostEqual(s_sf.status.get_dmg_amp(P), 0.20, places=4)

    async def test_defense_passive_unconditional(self):
        defense, neutral = self.session('Unknown', 'Defense'), self.session('Unknown', 'Unknown')
        before_d, before_n = defense.hp[E], neutral.hp[E]
        await turn(defense, 'attack', 'charge')
        await turn(neutral, 'attack', 'charge')
        self.assertEqual(before_d - defense.hp[E], hp_damage((before_n - neutral.hp[E]) * .86))

    async def test_kinetic_nullifies_without_consuming_shield(self):
        s = self.session()
        s.type_gimmicks.forced.add((E, 'kinetic_counter'))
        s.status.add_shield(E, 50)
        before = s.hp[E]
        await turn(s, 'attack', 'defense')
        self.assertEqual(s.hp[E], before)
        self.assertEqual(s.status.get_shield(E), 50)

    async def test_exact_critical_return_with_low_hp_and_reflect(self):
        s = self.session()
        s.hp[E] = 30
        s.ability.reflect_windows[E] = (100, 3)
        s.type_gimmicks.forced.update({(P, 'critical_strike'), (E, 'kinetic_counter')})
        before = s.hp[P]
        await turn(s, 'attack', 'defense')
        self.assertEqual(s.hp[E], 0)
        self.assertEqual(before - s.hp[P], 30)
        self.assertEqual(s.counter_damage_events, [{'kind': 'counter', 'target': P, 'amount': 30}])
        self.assertTrue(s.finished)

    async def test_both_player_orders_return_same_damage(self):
        for attacker, defender, actions in ((P, E, ('attack', 'defense')), (E, P, ('defense', 'attack'))):
            s = self.session('Attack', 'Defense') if attacker == P else self.session('Defense', 'Attack')
            s.type_gimmicks.forced.update({(attacker, 'critical_strike'), (defender, 'kinetic_counter')})
            a, d = s.hp[attacker], s.hp[defender]
            await turn(s, *actions)
            self.assertEqual(a - s.hp[attacker], d - s.hp[defender])

    async def test_special_reduction_and_no_type_critical(self):
        normal, kinetic = self.session(), self.session()
        kinetic.type_gimmicks.forced.add((E, 'kinetic_counter'))
        for s in (normal, kinetic):
            s.blades[P]['special_move'] = {'hits': 1, 'damage_per_hit': 200}
            s.special_stats[P] = s.blades[P]['stats']['special']
            s.stamina_manager.gauge[P] = 150
        n, k = normal.hp[E], kinetic.hp[E]
        await turn(normal, 'special', 'defense')
        await turn(kinetic, 'special', 'defense')
        # Defense's 60% Special guard precedes Defense-type mitigation and
        # the extra 30% Kinetic resistance; HP floors only after mitigation.
        self.assertEqual(n - normal.hp[E], 68)
        self.assertEqual(k - kinetic.hp[E], 48)
        self.assertFalse(kinetic.type_gimmicks.states[P].critical_strike_active)

    async def test_true_damage_special_bypasses_type_and_kinetic(self):
        s = self.session()
        s.blades[P]['special_move'] = {'hits': 1, 'damage_per_hit': 200, 'true_damage': True}
        s.special_stats[P] = s.blades[P]['stats']['special']
        s.stamina_manager.gauge[P] = 150
        s.type_gimmicks.forced.add((E, 'kinetic_counter'))
        s.status.add_shield(E, 100)
        before = s.hp[E]
        await turn(s, 'special', 'defense')
        self.assertEqual(before - s.hp[E], 200)

    async def test_avatar_special_riders_receive_type_mitigation(self):
        from cogs.avatar import NULL_BONUSES
        s = self.session()
        s.avatar_bonuses[P] = replace(NULL_BONUSES, special_move_percent=.25,
                                    special_move_flat=20, ult_adds_attack_stat=True)
        s.blades[P]['special_move'] = {'hits': 1, 'damage_per_hit': 200}
        s.special_stats[P] = s.blades[P]['stats']['special']
        s.stamina_manager.gauge[P] = 150
        before = s.hp[E]
        await turn(s, 'special', 'defense')
        self.assertEqual(before - s.hp[E], 208)

    async def test_kinetic_exact_return_after_avatar_mitigation(self):
        s = self.session()
        s.type_gimmicks.forced.update({(P, 'critical_strike'), (E, 'kinetic_counter')})
        before_a, before_d = s.hp[P], s.hp[E]
        with patch('cogs.battle.avatar_combat.absorb_incoming',
                   side_effect=lambda session, d, a, damage: (damage / 2, 99 if damage > 0 else 0, [])):
            await turn(s, 'attack', 'defense')
        self.assertEqual(before_a - s.hp[P], before_d - s.hp[E])

    async def test_button_validation(self):
        s = self.session()
        response = SimpleNamespace(send_message=AsyncMock())
        interaction = SimpleNamespace(response=response)
        s.stamina_manager.stamina[P] = 0
        await s.submit_move(interaction, s.players[0], 'attack')
        self.assertEqual(s.moves[P], 'attack')
        response.send_message.assert_awaited_once()
        self.assertNotIn('Battle Stamina', response.send_message.call_args.args[0])
        await s.submit_move(interaction, s.players[0], 'charge')
        self.assertEqual(s.moves[P], 'attack')

        s2 = self.session()
        r2 = SimpleNamespace(send_message=AsyncMock())
        s2.stamina_manager.stamina[P] = 0
        await s2.submit_move(SimpleNamespace(response=r2), s2.players[0], 'special')
        self.assertIsNone(s2.moves[P])
        await s2.submit_move(SimpleNamespace(response=r2), s2.players[0], 'charge')
        self.assertEqual(s2.moves[P], 'charge')

        s3 = self.session()
        r3 = SimpleNamespace(send_message=AsyncMock())
        s3.stamina_manager.stamina[P] = 0
        s3.stamina_manager.gauge[P] = 150
        await s3.submit_move(SimpleNamespace(response=r3), s3.players[0], 'special')
        self.assertEqual(s3.moves[P], 'special')

        s4 = self.session()
        r4 = SimpleNamespace(send_message=AsyncMock())
        s4.stamina_manager.stamina[P] = 0
        await s4.submit_move(SimpleNamespace(response=r4), s4.players[0], 'defense')
        self.assertEqual(s4.moves[P], 'defense')

    async def test_boss_low_stamina_moves_allowed(self):
        import discord
        from cogs.battle.boss import boss_battle as bb
        from cogs.battle.boss.blade_abilities import BladeKit
        player = SimpleNamespace(id=1, display_name='Player', mention='<@1>')
        actor = boss_ai.Fighter('Attack', 1000, 1000, 300, 300, 200, sp=0.0, sp_max=10.0)
        fight = bb.BossFight(player, 'argus', party=[player],
                             _fighters={1: actor}, _kits={1: BladeKit({})},
                             _blades={1: {}})
        fight.boss.sp = 0.0
        self.assertFalse(fight.boss.can(boss_ai.MOVE_ATTACK))

        cog = SimpleNamespace(_spawn=lambda *a, **k: None)
        view = bb.BossView(cog, fight)
        view.push = AsyncMock()
        btns = {getattr(c, 'label', ''): c for c in view.children if isinstance(c, discord.ui.Button)}
        self.assertFalse(btns['Attack'].disabled)
        self.assertFalse(btns['Defend'].disabled)
        self.assertFalse(btns['Recover'].disabled)
        self.assertFalse(btns['Charge'].disabled)
        self.assertTrue(btns['SPECIAL'].disabled)

        actor.gauge = boss_ai.SPECIAL_GAUGE_MAX
        view._build()
        btns_sp = {getattr(c, 'label', ''): c for c in view.children if isinstance(c, discord.ui.Button)}
        self.assertFalse(btns_sp['SPECIAL'].disabled)

        inter = SimpleNamespace(
            user=player,
            channel=SimpleNamespace(),
            response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
        )
        await btns['Attack'].callback(inter)
        inter.response.defer.assert_awaited_once()
        inter.response.send_message.assert_not_called()
        self.assertEqual(fight.turn, 1)

    async def test_form_change_updates_gimmick_identity(self):
        s = self.session('Balance', 'Unknown')
        rule = {'do': [{'op': 'evolve_form', 'type': 'Attack'}]}
        s.ability._run_ops(rule, 'Form', P, E, 'attack', 0, 0, [])
        self.assertEqual(s.type_gimmicks.types[P], 'attack')
        self.assertAlmostEqual(effective_stats(s, P)['attack'], 330)

    async def test_normal_and_stamina_healing_and_caps(self):
        for t, expected in (('Unknown', 100), ('Stamina', 140)):
            s = self.session(t, 'Unknown')
            s.hp[P] = s.max_hp_per_player[P] - 400
            s.stability_manager.stability[P] = 50
            before = s.hp[P]
            await turn(s, 'stamina', 'charge')
            self.assertEqual(s.hp[P] - before, expected)
            self.assertEqual(s.stability_manager.stability[P], 58)
            self.assertLessEqual(s.stamina[P], s.stamina_manager.cap_for(P))
            await turn(s, 'stamina', 'charge')
            await turn(s, 'stamina', 'charge')
            await turn(s, 'stamina', 'charge')
            self.assertEqual(s.hp[P], s.max_hp_per_player[P])

    async def test_attack_vs_stamina_neutralizes_heal_but_recovers_stamina(self):
        s = self.session('Unknown', 'Unknown')
        s.hp[P] = 500
        s.hp[E] = 500
        s.stamina_manager.stamina[E] = 0
        s.stamina_manager.max_stamina[E] = 10
        before_e_hp = s.hp[E]
        await turn(s, 'attack', 'stamina')
        # E took damage from Attack and did NOT heal HP
        self.assertLess(s.hp[E], before_e_hp)
        # E still recovered Battle Stamina
        self.assertGreater(s.stamina[E], 0)
        # Defense vs Stamina allows normal healing
        s.hp[E] = 500
        before_e_hp2 = s.hp[E]
        await turn(s, 'defense', 'stamina')
        # E healed 100 HP minus defense hit damage (43), so net HP increased
        self.assertGreater(s.hp[E], before_e_hp2)

    async def test_overdrive_replaces_normal_and_caps(self):
        s = self.session('Stamina', 'Unknown')
        s.type_gimmicks.forced.add((P, 'overdrive'))
        s.hp[P] -= 400
        s.stamina_manager.stamina[P] = 0
        s.stamina_manager.max_stamina[P] = 10
        s.stability_manager.stability[P] = 50
        before = s.hp[P]
        await turn(s, 'stamina', 'charge')
        self.assertEqual(s.hp[P] - before, 200)
        self.assertEqual(s.stamina[P], 6)
        self.assertEqual(s.stability_manager.stability[P], 80)
        await turn(s, 'stamina', 'charge')
        self.assertEqual(s.stamina[P], 10)
        self.assertEqual(s.stability_manager.stability[P], s.stability_manager.max[P])

    async def test_balance_morph_refresh_and_expiry(self):
        s = self.session('Balance', 'Unknown')
        self.assertAlmostEqual(effective_stats(s, P)['attack'], 309.9)
        self.assertAlmostEqual(effective_stats(s, P)['defense'], 309.9)
        self.assertAlmostEqual(effective_stats(s, P)['stamina'], 206.6)
        engine = s.type_gimmicks
        engine.forced.add((P, 'adaptive_morph'))
        for _ in range(4):
            await turn(s, 'charge', 'charge')
            self.assertAlmostEqual(effective_stats(s, P)['attack'], 325.395)
        engine.forced.clear()
        await turn(s, 'charge', 'charge')
        await turn(s, 'charge', 'charge')
        self.assertAlmostEqual(effective_stats(s, P)['attack'], 309.9)
        self.assertEqual(s.max_hp_per_player[P], s.base_max_hp[P])

    async def test_finish_ringout_spin_burst_draw(self):
        for kind in ('ringout', 'survival', 'burst', 'draw'):
            s = self.session('Balance', 'Balance')
            if kind == 'ringout':
                s.stability_manager.stability[P] = 0
            elif kind == 'survival':
                s.stamina_manager.max_stamina[P] = 0
                s.stamina_manager.stamina[P] = 0
            elif kind == 'burst':
                s.hp[P] = 1
            else:
                s.hp[P] = s.hp[E] = 0
            await turn(s, 'charge' if kind == 'survival' else 'attack', 'attack')
            self.assertTrue(s.finished, kind)
            if kind == 'draw':
                self.assertIsNone(s.winner_id)
            else:
                self.assertEqual(s.finish_for(P), kind)

    async def test_real_ability_stat_effect_reaches_formula_once(self):
        buffed, plain = self.session('Unknown', 'Unknown'), self.session('Unknown', 'Unknown')
        buffed.status.add_buff(P, 'attack', 100, 3)
        b, p = buffed.hp[E], plain.hp[E]
        await turn(buffed, 'attack', 'attack')
        await turn(plain, 'attack', 'attack')
        self.assertEqual(b - buffed.hp[E], 135)
        self.assertEqual(p - plain.hp[E], 102)

    async def test_attack_mirror_clash_penalty(self):
        s = self.session('Attack', 'Attack')
        p_stab = s.stability_manager.stability[P]
        e_stab = s.stability_manager.stability[E]
        await turn(s, 'attack', 'attack')
        self.assertEqual(p_stab - s.stability_manager.stability[P], 10)
        self.assertEqual(e_stab - s.stability_manager.stability[E], 10)

    async def test_attack_vs_defense_stability_costs_and_counter_penalty(self):
        s = self.session('Attack', 'Defense')
        p_stab = s.stability_manager.stability[P]
        await turn(s, 'attack', 'defense')
        self.assertEqual(p_stab - s.stability_manager.stability[P], 15)

    async def test_attack_vs_stamina_strips_defender_stability(self):
        s = self.session('Attack', 'Stamina')
        p_stab = s.stability_manager.stability[P]
        e_stab = s.stability_manager.stability[E]
        await turn(s, 'attack', 'charge')
        self.assertEqual(p_stab - s.stability_manager.stability[P], 10)
        self.assertEqual(e_stab - s.stability_manager.stability[E], 6)

    async def test_defense_mirror_clash_penalty(self):
        s = self.session('Defense', 'Defense')
        p_stab = s.stability_manager.stability[P]
        e_stab = s.stability_manager.stability[E]
        await turn(s, 'defense', 'defense')
        self.assertEqual(p_stab - s.stability_manager.stability[P], 3)
        self.assertEqual(e_stab - s.stability_manager.stability[E], 3)

    async def test_zero_stability_prevents_stamina_heal_resurrection(self):
        s = self.session('Attack', 'Stamina')
        # Simulate E dropping to 0 stability mid-turn (e.g. from an attack or ability like Guilty Upper)
        s.stability_manager.stability[E] = 0
        await turn(s, 'charge', 'stamina')
        # E was at 0 stability, so Stamina recovery must NOT resurrect them to > 0
        self.assertEqual(s.stability_manager.stability[E], 0)
        self.assertTrue(s.finished)
        self.assertEqual(s.finish_for(E), 'ringout')

    async def test_guilty_longinus_uppercut_ringout_against_stamina(self):
        from utils.database import get_beyblade
        s = self.session('Attack', 'Stamina')
        gl = get_beyblade("Guilty Longinus")
        s.blades[P] = copy.deepcopy(gl)
        s.blades[P]['stats'] = {'attack': 300, 'defense': 300, 'stamina': 200, 'hp': 1000, 'special': 200}
        # Set E to 2 stability and plenty of HP so HP damage doesn't burst them
        s.stability_manager.stability[E] = 2
        s.hp[E] = 2000
        s.max_hp_per_player[E] = 2000
        # Prime guilty_upper counter to 2 stacks so this hit is the 3rd hit
        s.ability.counters[(P, "guilty_upper")] = 2
        # P attacks, E uses stamina
        await turn(s, 'attack', 'stamina')
        # Guilty Upper deals -25 stability, dropping E to 0.
        # Stamina action must not resurrect E to +12, and E must be rung out.
        self.assertEqual(s.stability_manager.stability[E], 0)
        self.assertTrue(s.finished)
        self.assertEqual(s.finish_for(E), 'ringout')


class BossTests(unittest.TestCase):
    def fighter(self, t='', hp=1000):
        return boss_ai.Fighter('test', hp, hp, 300, 300, 200,
                               sp=10, sp_max=10, level=100, bey_type=t)

    def test_boss_normal_formula_and_passive(self):
        a, b = self.fighter('Attack'), self.fighter('Defense')
        self.assertAlmostEqual(boss_ai._raw_damage(a, dst=b), 112.0)
        with patch('random.random', return_value=.99):
            result = boss_ai.resolve(a, b, 'attack', 'charge')
        self.assertEqual(result['dmg_to_b'], 96)

    def test_boss_critical_counter_and_clone(self):
        a, b = self.fighter('Attack'), self.fighter('Defense')
        with patch('random.random', return_value=0):
            result = boss_ai.resolve(a, b, 'attack', 'defense')
        self.assertEqual(1000 - a.hp, 1000 - b.hp)
        self.assertEqual(result['kinetic_return_a'], 1000 - b.hp)
        clone = a.clone()
        self.assertEqual(clone.level, a.level)
        self.assertEqual(clone.bey_type, a.bey_type)
        self.assertEqual(clone.morph_rounds, a.morph_rounds)

    def test_boss_overdrive(self):
        a, b = self.fighter('Stamina'), self.fighter()
        a.hp, a.sp, a.stability = 600, 0, 40
        with patch('random.random', return_value=0):
            result = boss_ai.resolve(a, b, 'stamina', 'charge')
        self.assertEqual(a.hp, 800)
        self.assertEqual(a.sp, 6)
        self.assertEqual(a.stability, 70)

    def test_boss_heals_after_damage_in_both_player_orders(self):
        for healer_first in (True, False):
            healer, attacker = self.fighter(), self.fighter()
            actors = (healer, attacker) if healer_first else (attacker, healer)
            moves = ('stamina', 'attack') if healer_first else ('attack', 'stamina')
            with patch('random.random', return_value=.99):
                result = boss_ai.resolve(*actors, *moves)
            tag = 'a' if healer_first else 'b'
            damage = result['dmg_to_' + tag]
            self.assertGreater(damage, 0)
            self.assertEqual(result['heal_' + tag], min(100, damage))
            self.assertEqual(healer.hp, 1000 - damage + min(100, damage))

    def test_dead_boss_healer_does_not_recover_or_report_healing(self):
        healer, attacker = self.fighter('Stamina'), self.fighter()
        healer.hp, healer.stability, healer.sp = 1, 40, 0
        with patch('random.random', return_value=0):
            result = boss_ai.resolve(attacker, healer, 'attack', 'stamina')
        self.assertEqual(healer.hp, 0)
        self.assertEqual(result['heal_b'], 0)
        self.assertEqual(healer.healed_total, 0)
        self.assertEqual(healer.stability, 40)
        self.assertEqual(healer.sp, 0)

    def test_boss_overdrive_heals_current_turn_damage_with_caps(self):
        healer, attacker = self.fighter('Stamina'), self.fighter()
        healer.stability, healer.sp = 95, 9
        with patch('random.random', return_value=0):
            result = boss_ai.resolve(attacker, healer, 'attack', 'stamina')
        self.assertEqual(result['heal_b'], result['dmg_to_b'])
        self.assertEqual(healer.hp, healer.max_hp)
        self.assertEqual(healer.sp, healer.sp_max)
        self.assertEqual(healer.stability, healer.max_stability)

    def test_named_boss_special_preserves_player_healing_report(self):
        from cogs.battle.boss import boss_battle as bb, argus
        from cogs.battle.boss.blade_abilities import BladeKit
        player = SimpleNamespace(id=1, display_name='Player', mention='<@1>')
        actor = self.fighter('Stamina', hp=10000)
        actor.hp = 8000
        fight = bb.BossFight(player, 'argus', party=[player],
                             _fighters={1: actor}, _kits={1: BladeKit({})},
                             _blades={1: {}})
        with patch('random.random', return_value=.99):
            result = fight._fire_special('watchfire', 'stamina', argus)
        self.assertEqual(result['heal_b'], 140)
        self.assertEqual(actor.hp, 8000 - result['dmg_to_b'] + 140)
        # Authored drain logs only the HP it actually restores at the cap.
        fight.boss.hp = fight.boss.max_hp - 10
        with patch.object(argus, 'special_damage', return_value=(0, {'drain': 500})), \
             patch('random.random', return_value=.99):
            result = fight._fire_special('watchfire', 'charge', argus)
        self.assertEqual(result['heal_a'], 10)
        self.assertEqual(fight.boss.hp, fight.boss.max_hp)

    def test_named_boss_special_uses_shared_kinetic_pipeline(self):
        from cogs.battle.boss import boss_battle as bb
        from cogs.battle.boss import argus as argus
        from cogs.battle.boss.blade_abilities import BladeKit
        player = SimpleNamespace(id=1, display_name='Player', mention='<@1>')
        def fight():
            actor = self.fighter('Defense', hp=10000)
            return bb.BossFight(player, 'argus', party=[player],
                                _fighters={1: actor}, _kits={1: BladeKit({})},
                                _blades={1: {}})
        normal, kinetic = fight(), fight()
        with patch('random.random', return_value=.99):
            ordinary = normal._fire_special('watchfire', 'defense', argus)
        with patch('random.random', return_value=0):
            countered = kinetic._fire_special('watchfire', 'defense', argus)
        self.assertLessEqual(abs(countered['dmg_to_b'] - ordinary['dmg_to_b'] * .7), 1)
        self.assertTrue(countered['gimmicks'])

    def test_search_does_not_roll_live_gimmicks(self):
        a, b = self.fighter('Attack'), self.fighter('Defense')
        with patch('random.random', side_effect=AssertionError('search rolled RNG')):
            boss_ai.resolve(a.clone(), b.clone(), 'attack', 'defense', simulate=True)
        self.assertEqual(a.hp, 1000)
