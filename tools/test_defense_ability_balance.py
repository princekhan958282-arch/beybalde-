"""Defensive Specials and low-tier Defense abilities through real BattleSession."""
import copy
import math
import random
import unittest
from unittest.mock import patch

from tools import sim_story as H
from cogs.battle import special_guard
from cogs.story.unknown import original_bey
from utils.database import get_beyblade

BLOCKS = (
    ("Acid Anubion", .35, 2),
    ("Epic Evipero", .30, 1),
    ("Baldur Bumper", .40, 2),
    ("Variant Lucifer", .40, 1),
)


class DefenseBalanceTests(unittest.IsolatedAsyncioTestCase):
    async def build(self, name, *, no_block=False, reverse=False, enemy_special=None, level=100, no_passive=False):
        blade = copy.deepcopy(get_beyblade(name))
        if no_block:
            blade['special_move'].pop('block_pct', None)
        if no_passive:
            blade['ability'], blade['abilities'] = {}, []
        enemy = copy.deepcopy(get_beyblade('Victory Valkyrie'))
        enemy['abilities'], enemy['ability'] = [], {}
        if enemy_special is not None:
            enemy['special_move'] = enemy_special
        defender, attacker = ('102', '101') if reverse else ('101', '102')
        H.seed_profile(defender, blade=name)
        H.seed_profile(attacker, blade=enemy['name'])
        players = H.FakePlayer(101, 'One'), H.FakePlayer(102, 'Two')
        s = await H.BattleSession.create(
            None, H.FakeChannel(), *players,
            *((enemy, blade) if reverse else (blade, enemy)),
            payout=False, avatars_enabled=False, bey_level=level)
        s.type_gimmicks.rng = lambda: .99
        return s, defender, attacker

    async def play(self, s, defender, attacker, defend_move, attack_move, roll=.99):
        # Real attacks/specials and round boundaries; replenish only these
        # resource gauges in the test fixture to observe further full rounds.
        for key in (defender, attacker):
            s.stamina_manager.stamina[key] = s.stamina_manager.cap_for(key)
            s.stability_manager.stability[key] = s.stability_manager.max[key]
            s.stamina_manager.gauge[key] = 150
        s.moves = {defender: defend_move, attacker: attack_move}
        before = dict(s.hp)
        with patch.object(random, 'random', return_value=roll):
            await s._resolve_round()
        self.assertFalse(s.finished, s.channel.text())
        return tuple(before[key] - s.hp[key] for key in (defender, attacker))

    async def test_four_specials_block_only_following_full_rounds(self):
        for reverse in (False, True):
            for name, pct, turns in BLOCKS:
                with self.subTest(name=name, reverse=reverse):
                    s, d, a = await self.build(name, reverse=reverse)
                    ctrl, _, _ = await self.build(name, no_block=True, reverse=reverse)
                    first = await self.play(s, d, a, 'special', 'attack')
                    before = await self.play(ctrl, d, a, 'special', 'attack')
                    self.assertEqual(first, before)  # does not favor first actor
                    self.assertEqual(s._special_blocks[d][:3], (2, 1+turns, pct))
                    for i in range(turns):
                        active = await self.play(s, d, a, 'charge', 'attack')
                        old = await self.play(ctrl, d, a, 'charge', 'attack')
                        self.assertGreater(old[0], active[0])
                        self.assertGreater(active[0], 0)
                    expired = await self.play(s, d, a, 'charge', 'attack')
                    old = await self.play(ctrl, d, a, 'charge', 'attack')
                    self.assertEqual(expired, old)
                    self.assertNotIn(d, s._special_blocks)

    async def test_guard_at_low_and_mid_levels(self):
        for level in (1, 50):
            for name, pct, turns in BLOCKS:
                with self.subTest(name=name, level=level):
                    enemy_special = {'name':'Test clash','hits':1,'damage_per_hit':100}
                    s, d, a = await self.build(name, level=level, enemy_special=enemy_special)
                    ctrl, _, _ = await self.build(name, no_block=True, level=level,
                                                   enemy_special=enemy_special)
                    # Keep this fixture out of early ring-out territory
                    # without changing the real level-normalized combat stats.
                    for battle in (s, ctrl):
                        for key in (d, a):
                            battle.stability_manager.max[key] = 500
                    await self.play(s, d, a, 'special', 'stamina')
                    await self.play(ctrl, d, a, 'special', 'stamina')
                    self.assertEqual(s._special_blocks[d][:3], (2, 1+turns, pct))
                    active = await self.play(s, d, a, 'charge', 'special')
                    old = await self.play(ctrl, d, a, 'charge', 'special')
                    self.assertGreater(old[0], active[0])

    async def test_ordinary_multihit_and_true_damage_and_shields(self):
        for is_true in (False, True):
            with self.subTest(true=is_true):
                sp = {'name':'Test barrage','hits':3,'damage_per_hit':100,'true_damage':is_true}
                s, d, a = await self.build('Acid Anubion', enemy_special=sp)
                ctrl, _, _ = await self.build('Acid Anubion', no_block=True, enemy_special=sp)
                await self.play(s,d,a,'special','stamina')
                await self.play(ctrl,d,a,'special','stamina')
                # A shared shield absorbs its portion first. Bracing protects
                # only ordinary HP damage and applies on each of the 3 hits.
                s.status.add_shield(d,60)
                ctrl.status.add_shield(d,60)
                with patch.object(special_guard,'reduce_block',wraps=special_guard.reduce_block) as blocks:
                    active = await self.play(s,d,a,'charge','special')
                old = await self.play(ctrl,d,a,'charge','special')
                if is_true:
                    self.assertEqual(active,old)
                    self.assertEqual(blocks.call_count,0)
                    self.assertEqual(s.status.get_shield(d),60)
                    self.assertEqual(ctrl.status.get_shield(d),60)
                else:
                    self.assertLess(active[0],old[0])
                    self.assertEqual(s.status.get_shield(d),0)
                    self.assertEqual(ctrl.status.get_shield(d),0)
                    # Each hit invokes the reduction, rather than only the
                    # first or once on the already-shielded aggregate.
                    self.assertEqual(blocks.call_count,3)
                    self.assertTrue(all(call.args[2] > 0 for call in blocks.call_args_list))

    async def test_guard_refresh_does_not_stack_or_leak(self):
        s,d,a = await self.build('Baldur Bumper')
        await self.play(s,d,a,'special','stamina')
        self.assertEqual(s._special_blocks[d][:3],(2,3,.4))
        await self.play(s,d,a,'special','attack')
        self.assertEqual(s._special_blocks[d][:3],(2,4,.4))
        self.assertEqual(special_guard.reduce_block(s,d,100,[]),60)
        self.assertEqual(special_guard.reduce_block(s,a,100,[]),100)
        fresh,fd,fa=await self.build('Baldur Bumper')
        self.assertEqual(special_guard.reduce_block(fresh,fd,100,[]),100)
        # Copied abilities (Unknown) and custom copies with matching name/ID
        # aren't genuine casts of these authored Specials.
        blade=s.blades[d]
        unknown,_=original_bey(1,blade)
        custom={**blade,'custom':True}
        other={**blade,'id':'custom_test'}
        for candidate in (unknown,custom,other,{**blade,'boss_source':'some copy'}):
            special_guard.activate_block(fresh,fd,candidate,blade['special_move'],[])
            self.assertFalse(getattr(fresh,'_special_blocks',{}))

    async def test_lucifer_barrier_blades_reduction_is_not_chance_gated(self):
        from cogs.battle.boss.blade_abilities import BladeKit
        raw=copy.deepcopy(get_beyblade('Variant Lucifer'))
        old=copy.deepcopy(raw)
        for ability in [old['ability'],old['abilities'][0]]:
            ability.pop('rules',None)
        # Preserve the old co-op approximation, not a second flat reduction.
        self.assertEqual({k:v for k,v in vars(BladeKit(raw)).items() if k!='blade'},
                         {k:v for k,v in vars(BladeKit(old)).items() if k!='blade'})
        for level in (1,50,100):
            for reverse in (False,True):
                with self.subTest(level=level, reverse=reverse):
                    s,d,a=await self.build('Variant Lucifer',level=level,reverse=reverse)
                    c,_,_=await self.build('Variant Lucifer',level=level,reverse=reverse,no_passive=True)
                    actual=await self.play(s,d,a,'charge','attack',roll=.99)
                    old_damage=await self.play(c,d,a,'charge','attack',roll=.99)
                    self.assertLess(actual[0],old_damage[0])
                    self.assertIn('damage reduced by 20',s.channel.text())
                    n,_,_=await self.build('Variant Lucifer',level=level,reverse=reverse)
                    self.assertEqual((await self.play(n,d,a,'charge','attack',roll=.10))[0],0)
        # Silence must still suppress the passive. The Special's own block
        # window remains unchanged and is tested separately above.
        s,d,a=await self.build('Variant Lucifer')
        c,_,_=await self.build('Variant Lucifer',no_passive=True)
        s.status.silenced_turns[d]=3
        self.assertEqual(await self.play(s,d,a,'charge','attack'),
                         await self.play(c,d,a,'charge','attack'))

    async def test_legacy_percentages_are_real_percentage_points(self):
        for name,pct in (('Acid Anubion',18),('Baldur Bumper',20)):
            s,d,a = await self.build(name)
            g=s.ability.genetic
            self.assertEqual(g.knockout_resistance_pct(d,s.blades[d])[0],pct)
            self.assertEqual(s.ability.damage_filter._step4b_knockout_resist(d,s.blades[d],100,[]),
                             100-pct)
        for name,pct in (('Epic Evipero',15),('Big Bang Genesis',35)):
            s,d,a=await self.build(name)
            sm=s.stability_manager
            self.assertEqual(s.ability.genetic.burst_resistance_pct(d,s.blades[d]),pct)
            sm.stability[d]=100
            sm._apply(d,-40)
            self.assertEqual(sm.stability[d],60+math.floor(40*pct/100))
            sm._apply(d,-1)
            self.assertEqual(sm.stability[d],59+math.floor(40*pct/100))

    async def test_kerbeus_guard_scaling_once_per_round_cap_and_reflection(self):
        for lv in (1,50,100):
            with self.subTest(level=lv):
                s,d,a=await self.build('King Kerbeus',level=lv)
                mx=s.max_hp_per_player[d]
                blade=s.blades[d]
                eng=s.ability
                s.moves={d:'charge',a:'attack'}
                # Guard starts on actual Attack/Special attempts, not an
                # opponent's Stamina action or an idle move.
                eng._fire('on_defend',d,a,blade,'stamina','win',0,0,[])
                self.assertEqual(s.status.get_shield(d),0)
                eng._fire('on_defend',d,a,blade,'attack','win',100,0,[])
                expected=math.ceil(mx*.025)
                self.assertEqual(s.status.get_shield(d),expected)
                for _ in range(6):
                    eng._fire('on_defend',d,a,blade,'special','win',100,0,[])
                self.assertEqual(s.status.get_shield(d),expected)
                for i in range(8):
                    eng.tick_extras()
                    eng._fire('on_defend',d,a,blade,'special','win',100,0,[])
                self.assertEqual(s.status.get_shield(d),math.floor(mx*.08))
                # Direct actual incoming damage commits flat and percentage
                # reflects together; clipping/blocked damage cannot create it.
                s.status.shield_hp[d]=0
                eng.pending_reflection_hits[a]=[(100,[('reflect_flat',10,'Chain Blade'),
                                                        ('reflect_pct',5,'Chain Blade')])]
                hp=s.hp[a];eng.commit_reflections(a,0,[])
                self.assertEqual(s.hp[a],hp)
                eng.pending_reflection_hits[a]=[(100,[('reflect_flat',10,'Chain Blade'),
                                                        ('reflect_pct',5,'Chain Blade')])]
                eng.commit_reflections(a,50,[])
                self.assertEqual(s.hp[a],hp-13)

        s,d,a=await self.build('King Kerbeus')
        # Actual full-round damage and reflect: first hit sets next-contact
        # shield, second ordinary hit consumes it and renews it once.
        first=await self.play(s,d,a,'charge','attack')
        self.assertEqual(first[1],10+math.ceil(first[0]*.05))
        self.assertEqual(s.status.get_shield(d),math.ceil(s.max_hp_per_player[d]*.025))
        second=await self.play(s,d,a,'charge','attack')
        self.assertLess(second[0],first[0])
        self.assertEqual(second[1],10+math.ceil(second[0]*.05))


if __name__ == '__main__':
    unittest.main()
