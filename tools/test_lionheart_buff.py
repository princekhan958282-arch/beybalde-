"""Player-owned Lionheart Org defensive rework in real BattleSession."""
import math
import unittest
from tools.test_repeated_battle_audit import session, round_trace

NAME='LIONHEART SOVEREIGN org'
PLATES='lionheart_plates'
BANK='lionheart_reprisal'

class LionheartBuff(unittest.IsolatedAsyncioTestCase):
    async def test_plate_reflect_and_real_received_damage_bank(self):
        for level in (1,50,100):
            for reverse in (False,True):
                s,a,e=await session(NAME,level=level,reverse=reverse)
                bank=0
                for i in range(6):
                    s.hp.update(s.max_hp_per_player)
                    x=await round_trace(s,a,e,'charge','attack')
                    damage=x['damage'][e]
                    plates=min(i+1,5)
                    self.assertEqual(s.ability.counters[a,PLATES],plates)
                    self.assertIn(f'{plates*8}% absorbed',x['logs'])
                    # Reflection returns from the actual HP hit, after all
                    # other defenses, not the incoming projected amount.
                    self.assertEqual(x['hp_before'][e]-x['hp_after'][e],
                                     45+math.ceil(damage*.10))
                    bank=min(900,bank+math.floor(damage*.30))
                    self.assertEqual(s.ability.counters.get((a,BANK),0),bank)
                fresh,b,_=await session(NAME,level=level,reverse=reverse)
                self.assertEqual(fresh.ability.counters.get((b,BANK),0),0)

    async def test_special_bank_cap_blocked_hits_and_spend_once(self):
        for reverse in (False,True):
            s,a,e=await session(NAME,reverse=reverse)
            # A fully shielded ordinary Attack has no actual damage to store.
            s.status.add_shield(a,100000)
            x=await round_trace(s,a,e,'charge','attack')
            self.assertEqual(x['damage'][e],0)
            self.assertEqual(s.ability.counters.get((a,BANK),0),0)
            s.status.shield_hp[a]=0
            # The storage hook is the committed amount from a real 16-hit
            # Special; it must use total HP loss rather than number of hits.
            x=await round_trace(s,a,e,'charge','special') if s.stamina_manager.gauge[e]>=150 else None
            if x is None:
                s.stamina_manager.gauge[e]=150
                x=await round_trace(s,a,e,'charge','special')
            actual=x['damage'][e]
            self.assertEqual(s.ability.counters.get((a,BANK),0),math.floor(actual*.3))
            s.ability.counters[a,BANK]=899
            s.hp.update(s.max_hp_per_player)
            x=await round_trace(s,a,e,'charge','attack')
            self.assertGreater(x['damage'][e],3)
            self.assertEqual(s.ability.counters[a,BANK],900)
            # Stock true Special plus exactly 900 stored damage, no second
            # release and no consumption of the enemy's ordinary shield.
            s.hp.update(s.max_hp_per_player)
            s.hp[e]=s.max_hp_per_player[e]=10000
            s.status.add_shield(e,10000)
            x=await round_trace(s,a,e,'special','charge')
            self.assertEqual(s.ability.counters[a,BANK],0)
            self.assertEqual(s.status.get_shield(e),10000)
            y=await round_trace(s,a,e,'special','charge')
            self.assertEqual(x['damage'][a]-y['damage'][a],900)
            self.assertEqual(s.ability.counters[a,BANK],0)

    async def test_ability_two_disable_suppresses_bank_and_heart_once(self):
        for level in (1,50,100):
            for reverse in (False,True):
                s,a,e=await session(NAME,level=level,reverse=reverse)
                s.ability.ability_2_disabled[a]=True
                x=await round_trace(s,a,e,'charge','attack')
                self.assertGreater(x['damage'][e],0)
                self.assertEqual(s.ability.counters.get((a,BANK),0),0)
                max_hp=s.max_hp_per_player[a]
                s.hp[a]=int(max_hp*.55)+1
                x=await round_trace(s,a,e,'charge','charge')
                self.assertEqual(s.hp[a],x['hp_before'][a])
                s.hp[a]=int(max_hp*.50)
                x=await round_trace(s,a,e,'charge','charge')
                self.assertEqual(s.hp[a]-x['hp_before'][a],math.ceil(max_hp*.30))
                self.assertEqual(s.ability.resist_windows[a][0],35)
                self.assertIn('4 turn(s)',x['logs'])
                s.hp[a]=int(max_hp*.50)
                x=await round_trace(s,a,e,'charge','charge')
                self.assertEqual(s.hp[a],x['hp_before'][a])
