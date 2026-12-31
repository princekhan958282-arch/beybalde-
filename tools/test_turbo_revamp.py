"""Real BattleSession regression coverage for the three Turbo Beys."""
import copy
import math
import unittest
from tools.test_repeated_battle_audit import H, session, round_trace
from utils.spin_mode import resolve

def blade_mode(mode):
    name = 'Cho-Z Achilles'
    return resolve({'spin_mode': {name: mode}}, copy.deepcopy(H.get_beyblade(name)))

def restore(s):
    s.hp.update(s.max_hp_per_player)

class TurboRevamp(unittest.IsolatedAsyncioTestCase):
    async def test_valkyrie_and_sword_stack_and_max_special(self):
        for bey, counter, pierce, gauge in (
            ('Cho-Z Valkyrie', 'turbo', 25, 20),
            (blade_mode('Attack'), 'choz_sword', 15, 15),
        ):
            for level in (1, 50, 100):
                for reverse in (False, True):
                    with self.subTest(bey=counter, level=level, reverse=reverse):
                        s,a,e = await session(bey, level=level, reverse=reverse)
                        self.assertEqual(s.ability.attack_defense_pierce_pct(a,s.blades[a]),0)
                        for i in range(5):
                            restore(s)
                            x=await round_trace(s,a,e,'attack','stamina')
                            self.assertEqual(s.ability.counters[a,counter],min(i+1,4))
                            self.assertEqual(x['resources_after']['gauge'][a],gauge*(i+1))
                        base=s.blades[a]['stats']['attack']
                        self.assertEqual(s.status.get_buff_bonus(a,'attack'),4*round(base*.06))
                        self.assertEqual(s.ability.attack_defense_pierce_pct(a,s.blades[a]),pierce)
                        restore(s)
                        x=await round_trace(s,a,e,'special','charge')
                        # Maximum-stack Special bonus must be applied on each actual hit.
                        self.assertIn('more damage',s.blades[a]['abilities'][1]['description'])
                        self.assertIn('20%)' if counter=='turbo' else '25%)',x['logs'])
                        restore(s)
                        # Disable only ability 2 in the same fully stacked session:
                        # no base stats or stack state changes.
                        s.ability.ability_2_disabled[a]=True
                        y=await round_trace(s,a,e,'special','charge')
                        factor=1.2 if counter=='turbo' else 1.25
                        self.assertGreaterEqual(x['damage'][a],math.floor(y['damage'][a]*factor))
                        self.assertLessEqual(x['damage'][a],math.ceil(y['damage'][a]*factor)+4)
                        self.assertEqual(s.ability.counters[a,counter],4)
                        fresh,b,_=await session(bey,level=level,reverse=reverse)
                        self.assertEqual(fresh.ability.attack_defense_pierce_pct(b,fresh.blades[b]),0)

    async def test_achilles_shield_mode_and_fortress(self):
        for level in (1,50,100):
            for reverse in (False,True):
                s,a,e=await session(blade_mode('Defense'),level=level,reverse=reverse)
                self.assertEqual(s.blades[a]['active_spin_mode'],'Defense')
                self.assertEqual(s.blades[a]['special_move']['name'],'Turbo Shield')
                x=await round_trace(s,a,e,'special','charge')
                cap=s.max_hp_per_player[a]
                self.assertEqual(s.status.snapshot(a)['shield_hp'],math.ceil(cap*.04))
                s,a,e=await session(blade_mode('Defense'),level=level,reverse=reverse)
                for i in range(5):
                    restore(s)
                    x=await round_trace(s,a,e,'defense','attack')
                    self.assertEqual(s.ability.counters[a,'choz_shield'],min(i+1,4))
                    self.assertNotIn((a,'choz_sword'),s.ability.counters)
                self.assertEqual(s.status.get_buff_bonus(a,'defense'),4*round(s.blades[a]['stats']['defense']*.06))
                restore(s)
                # Reset leftover shield to isolate the full-stack grant.
                s.status.shield_hp[a]=0
                await round_trace(s,a,e,'special','charge')
                self.assertEqual(s.status.snapshot(a)['shield_hp'],math.ceil(cap*.08))
                restore(s)
                await round_trace(s,a,e,'special','charge')
                self.assertLessEqual(s.status.snapshot(a)['shield_hp'],math.ceil(cap*.10))

    async def test_spriggan_adapts_to_all_four_types_and_pierce_once(self):
        for enemy, shield_pct, atk_pct in (
            ('Victory Valkyrie',6,0),('Wild Wyvern',0,15),
            ('Drain Fafnir',0,15),('Storm Spriggan',4,10),
        ):
            for level in (1,50,100):
                for reverse in (False,True):
                    with self.subTest(enemy=enemy,level=level,reverse=reverse):
                        s,a,e=await session('Cho-Z Spriggan',enemy,level=level,reverse=reverse)
                        x=await round_trace(s,a,e,'special','charge')
                        self.assertEqual(s.status.snapshot(a)['shield_hp'],math.ceil(s.max_hp_per_player[a]*shield_pct/100))
                        self.assertEqual(s.status.get_buff_bonus(a,'attack'),round(s.blades[a]['stats']['attack']*atk_pct/100))
                        self.assertEqual(s.status.snapshot(e)['silenced_turns'],2 if atk_pct==15 else 0)
                        self.assertEqual(s.ability.counters[a,'zeta_pierce'],1)
                        restore(s)
                        await round_trace(s,a,e,'charge','charge')
                        self.assertEqual(s.ability.counters[a,'zeta_pierce'],1)
                        restore(s)
                        x=await round_trace(s,a,e,'attack','charge')
                        self.assertIn('25% DEF ignored',x['logs'])
                        self.assertEqual(s.ability.counters[a,'zeta_pierce'],0)
                        restore(s)
                        x=await round_trace(s,a,e,'attack','charge')
                        self.assertNotIn('25% DEF ignored',x['logs'])
                        restore(s)
                        await round_trace(s,a,e,'charge','charge')
                        self.assertEqual(s.status.get_buff_bonus(a,'attack'),0)

    async def test_turbo_guards_reflect_actual_landed_damage(self):
        for bey,reduction,reflect in ((blade_mode('Defense'),18,22),('Cho-Z Spriggan',12,20)):
            control=copy.deepcopy(H.get_beyblade(bey) if isinstance(bey,str) else bey)
            control['abilities']=[];control['ability']={}
            for level in (1,50,100):
                for reverse in (False,True):
                    s,a,e=await session(bey,level=level,reverse=reverse)
                    c,b,f=await session(control,level=level,reverse=reverse)
                    x=await round_trace(s,a,e,'charge','attack')
                    y=await round_trace(c,b,f,'charge','attack')
                    before=y['hp_before'][b]-y['hp_after'][b]
                    actual=x['hp_before'][a]-x['hp_after'][a]
                    self.assertEqual(actual,before-math.ceil(before*reduction/100))
                    self.assertEqual(x['hp_before'][e]-x['hp_after'][e],math.ceil(actual*reflect/100))
