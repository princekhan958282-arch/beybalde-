"""Targeted real-engine regressions for the December 31 low-performance buffs."""
import copy
import unittest

from tools.test_repeated_battle_audit import H, session, round_trace

# Previous authored tuning; replay the same real round and RNG against it.
PASSIVES = (
    ("Ferro Fengriff", {"passive_atk_bonus": 8}, ("smash_dmg_amp_pct",), 18, False),
    ("Fang Fenrir", {"passive_atk_bonus": 8}, ("stamina_drain_reduction_pct",), 18, True),
    ("Bahamut Blitz", {"passive_atk_bonus": 8}, ("stamina_drain_reduction_pct",), 22, True),
    ("DranSword", {"passive_atk_bonus": 10, "first_strike_dmg_amp_pct": .2}, ("stamina_drain_reduction_pct",), 25, True),
    ("Dragoon Fantom", {"passive_atk_bonus": 14, "smash_dmg_amp_pct": .18}, ("stamina_drain_reduction_pct",), 25, True),
    ("Galaxy Pegasus", {}, ("passive_atk_bonus", "stamina_drain_reduction_pct"), 25, True),
    ("Super Hyperion", {"passive_atk_bonus": 12, "smash_dmg_amp_pct": .15}, ("stamina_drain_reduction_pct",), 25, True),
    ("Dark Deathscyther", {"passive_atk_bonus": 12}, ("smash_dmg_amp_pct",), 22, False),
)

def control(name, updates, remove=()):
    blade = copy.deepcopy(H.get_beyblade(name))
    for ab in (blade['ability'], blade['abilities'][0]):
        ab.update(updates)
        for field in remove:
            ab.pop(field, None)
    return blade

class UnderperformingBeyBalance(unittest.IsolatedAsyncioTestCase):
    async def test_passive_buffs_in_real_attack_rounds(self):
        for name, values, remove, attack, cheaper in PASSIVES:
            for level in (1, 50, 100):
                for reverse in (False, True):
                    with self.subTest(name=name, level=level, reverse=reverse):
                        s,a,e = await session(name, level=level, reverse=reverse)
                        c,b,f = await session(control(name, values, remove), level=level, reverse=reverse)
                        self.assertEqual(s.status.get_buff_bonus(a, 'attack'), attack)
                        self.assertEqual(s.max_hp_per_player[a], c.max_hp_per_player[b])
                        if cheaper:
                            self.assertLess(s.stamina_manager.cost_for(a, 'attack'), c.stamina_manager.cost_for(b, 'attack'))
                        x = await round_trace(s,a,e,'attack','charge')
                        y = await round_trace(c,b,f,'attack','charge')
                        self.assertGreater(x['damage'][a], y['damage'][b])

    async def test_smash_buffs_on_special(self):
        for name, values, remove, _, _ in PASSIVES:
            if name not in ("Ferro Fengriff","DranSword","Dragoon Fantom","Super Hyperion","Dark Deathscyther"):
                continue
            for reverse in (False, True):
                s,a,e=await session(name,reverse=reverse)
                c,b,f=await session(control(name,values,remove),reverse=reverse)
                x=await round_trace(s,a,e,'special','charge')
                y=await round_trace(c,b,f,'special','charge')
                self.assertGreater(x['damage'][a],y['damage'][b],name)

    async def test_brave_last_stand_threshold_and_once_heal(self):
        for reverse in (False, True):
            s,a,e=await session('Brave Valkyrie',reverse=reverse)
            c,b,f=await session(control('Brave Valkyrie', {'hp_threshold':.4,'damage_boost':.4,'once_heal':20}),reverse=reverse)
            for ss,k in ((s,a),(c,b)):
                ss.hp[k]=int(ss.max_hp_per_player[k]*.45)
            x=await round_trace(s,a,e,'attack','charge')
            y=await round_trace(c,b,f,'attack','charge')
            self.assertGreater(x['damage'][a],y['damage'][b])
            self.assertEqual(x['hp_after'][a]-x['hp_before'][a],60)
            self.assertEqual(y['hp_after'][b]-y['hp_before'][b],0)
            s.hp[a]=int(s.max_hp_per_player[a]*.45)
            x=await round_trace(s,a,e,'attack','charge')
            self.assertEqual(x['hp_after'][a]-x['hp_before'][a],0)

    async def test_hollow_sustain_and_alter_adaptation(self):
        for reverse in (False, True):
            s,a,e=await session('Hollow Deathscyther',reverse=reverse)
            c,b,f=await session(control('Hollow Deathscyther', {'heal_per_drain':25,'stamina_steal':.5}),reverse=reverse)
            s.hp[a]-=100
            c.hp[b]-=100
            x=await round_trace(s,a,e,'attack','charge')
            y=await round_trace(c,b,f,'attack','charge')
            self.assertEqual(x['hp_after'][a]-x['hp_before'][a],45)
            self.assertEqual(y['hp_after'][b]-y['hp_before'][b],25)
            self.assertAlmostEqual(y['resources_after']['stamina'][f]-x['resources_after']['stamina'][e],.5)
            s,a,e=await session('Alter Cognite',reverse=reverse)
            c,b,f=await session(control('Alter Cognite', {'mode_atk_bonus':12,'mode_stamina_bonus':12,'stamina_drain_reduction_pct':.12}),reverse=reverse)
            self.assertEqual(s.status.get_buff_bonus(a,'stamina'),20)
            self.assertLess(s.stamina_manager.cost_for(a,'attack'),c.stamina_manager.cost_for(b,'attack'))
            await round_trace(s,a,e,'attack','charge')
            await round_trace(c,b,f,'attack','charge')
            self.assertGreater(s.status.get_buff_bonus(a,'attack'),c.status.get_buff_bonus(b,'attack'))
