"""Whole playable Blader roster checks through BattleSession and legacy Boss AI."""
import copy
import unittest
from collections import Counter
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from tools import sim_story as H
from tools.test_burst_blader_roster import apply_conditions, fixture_moves, fingerprint
from tools.test_repeated_battle_audit import round_trace
from cogs.avatar.avatar_engine import avatar_engine
from cogs.avatar.avatar_progress import slugify
from cogs.avatar.avatar_utils import is_bit_beast
from cogs.avatar.avatar_skill_display import skill_description
from cogs.battle.skill_views import BladerSkillPicker
from cogs.battle.boss import boss_ai as AI
from cogs.battle.battle_skills import SkillState

avatar_engine.load()
BLADERS = [a for a in avatar_engine.get_all_avatars() if not is_bit_beast(a)]


async def session(card, slot, level=1, reverse=False):
    key, other = ('102', '101') if reverse else ('101', '102')
    neutral = dict(name='Blader audit fixture', type='Balance', spin_direction='Right',
                   stats=dict(hp=100, attack=100, defense=100, stamina=100, special=100),
                   abilities=[], special_move=dict(name='Audit Special', hits=1, damage_per_hit=90))
    blade = H.get_beyblade('Azeroth Veyrath') if card['id'] == 'avatar_veyrath' else neutral
    aid = card['id']
    progress = {'cards': {aid: {'level': 5 if level == 5 else 1, 'skills': {
        slugify(card['skills'][slot-1]['name']): level}}}}
    H.seed_profile(int(key), equipped_avatar=aid, avatar_inventory=[aid], avatar=progress)
    H.seed_profile(int(other))
    s = await H.BattleSession.create(None, H.FakeChannel(), H.FakePlayer(101,'A'),
        H.FakePlayer(102,'B'), copy.deepcopy(blade if key=='101' else neutral),
        copy.deepcopy(blade if key=='102' else neutral), payout=False, bey_level=100 if level==5 else 1)
    s.type_gimmicks.rng = lambda: .99
    apply_conditions(s, key, other, {'do': []})
    s.skills_manager.states[key].blader_energy = 100
    s.stamina_manager.gauge[other] = 100
    return s, key, other


class BladerAudit(unittest.IsolatedAsyncioTestCase):
    async def test_original_generation_uses_authored_costs(self):
        for card in BLADERS:
            if card['rarity'] != 'Original Generation':
                continue
            s, key, _ = await session(card, 1)
            self.assertEqual([sk['cost'] for sk in s.skills_manager.get_blader_skills(key)],
                             [40, 60, 100], card['name'])

    async def test_skill_bonus_scaled_exactly_once(self):
        card = avatar_engine.get_avatar('avatar_x002')
        s, key, other = await session(card, 2, 5)
        self.assertTrue(s.skills_manager.select_blader_skill(key, 2)[0])
        s.moves = {key:'attack', other:'stamina'}
        s.skills_manager.begin_round([])
        self.assertAlmostEqual(s.avatar_bonuses[key].crit_percent, .44)
        self.assertAlmostEqual(s.avatar_bonuses[key].gauge_on_crit, 55)
        self.assertIsNone(s.skills_manager.effect(key, 'skill_empower'))

    async def test_late_private_picker_cannot_spend_energy_after_move_locked(self):
        card = avatar_engine.get_avatar('avatar_s107')
        s, key, other = await session(card, 1)
        picker = BladerSkillPicker(s, key)
        s.moves[key] = 'attack'
        interaction = SimpleNamespace(user=SimpleNamespace(id=int(key)), response=SimpleNamespace(
            send_message=AsyncMock(), edit_message=AsyncMock()))
        await picker.children[0].callback(interaction)
        self.assertEqual(s.skills_manager.get_blader_energy(key),100)
        interaction.response.send_message.assert_awaited_once()

    async def test_shu_adaptation_never_grants_full_long_duration_pierce(self):
        card=avatar_engine.get_avatar('avatar_s108')
        s,key,other=await session(card,1)
        s.move_counts[other]={'defense':10}
        self.assertTrue(s.skills_manager.select_blader_skill(key,1)[0])
        s.moves={key:'attack',other:'defense'}
        s.skills_manager.begin_round([])
        self.assertAlmostEqual(s.ability.pierce_pct(key,s.blades[key]),25)
        await round_trace(s,key,other,'attack','defense')
        self.assertEqual(s.status.get_duration('ignore_defense_turns',key),0)
        await round_trace(s,key,other,'attack','defense')
        self.assertEqual(s.ability.pierce_pct(key,s.blades[key]),0)
        self.assertEqual(s.status.get_duration('ignore_defense_turns',key),0)

    def test_tala_all_slots_legacy_boss(self):
        card = avatar_engine.get_avatar('avatar_og_tala')
        for slot in (1,2,3):
            a=AI.Fighter('Boss',5000,5000,120,100,200,sp=30,sp_max=30,bey_type='Balance')
            b=AI.Fighter('Player',5000,5000,200,100,300,sp=30,sp_max=30,bey_type='Balance')
            b.avatar_card=card
            b.avatar_combat_state={'states':{'b':SkillState(energy=100,pending=slot)}}
            result=AI.resolve(a,b,'attack','attack')
            self.assertEqual(b.avatar_combat_state['states']['b'].energy,100-card['skills'][slot-1]['energy_cost'])
            self.assertTrue(any(card['skills'][slot-1]['name'] in line for line in result['gimmicks']))
            self.assertLess(a.hp,5000)

    async def test_deathless_keeps_its_own_duration_after_slot_expires(self):
        from cogs.battle.avatar_combat import guard_lethal
        card=avatar_engine.get_avatar('avatar_x002')
        s,k,o=await session(card,3)
        mgr=s.skills_manager
        self.assertTrue(mgr.select_blader_skill(k,3)[0])
        s.moves={k:'charge',o:'charge'}
        mgr.begin_round([])
        mgr.end_round([])
        s.round += 1
        mgr.begin_round([])
        s.hp[k]=10
        damage,_=guard_lethal(s,k,100)
        self.assertEqual(damage,9)
        s.hp[k]=1
        mgr.end_round([])
        self.assertEqual(s.avatar_skill_slots[k],0)
        s.round+=1
        self.assertEqual(guard_lethal(s,k,100)[0],0)
        s.round+=1
        self.assertEqual(guard_lethal(s,k,100)[0],100)

    async def test_tala_signature_respects_shield_invulnerability_and_deathless(self):
        from cogs.avatar.avatar_engine import AvatarBonuses
        card=avatar_engine.get_avatar('avatar_og_tala')
        s,k,o=await session(card,1)
        mgr=s.skills_manager
        s.hp[o]=1000
        s.status.add_shield(o,100)
        s.status.set_invulnerable(o,1)
        self.assertEqual(mgr._signature_damage(k,o,250,'Tala',[]),0)
        self.assertEqual(s.status.get_shield(o),100)
        s.status.set_invulnerable(o,0)
        self.assertEqual(mgr._signature_damage(k,o,250,'Tala',[]),150)
        self.assertEqual(s.status.get_shield(o),0)
        s.hp[o]=20
        s.avatar_bonuses[o]=AvatarBonuses(immortal_rounds=2)
        self.assertEqual(mgr._signature_damage(k,o,250,'Tala',[]),19)
        self.assertEqual(s.hp[o],1)

    async def test_tala_drain_does_not_steal_stamina(self):
        card=avatar_engine.get_avatar('avatar_og_tala')
        s,k,o=await session(card,2)
        s.stamina_manager.stamina.update({k:20,o:50})
        s.skills_manager._apply_blader_skill_effect(k,o,{'raw':card['skills'][1]},[])
        self.assertEqual(s.stamina_manager.stamina[k],20)
        self.assertEqual(s.stamina_manager.stamina[o],44)

    async def test_npc_paid_skill_expires(self):
        card=avatar_engine.get_avatar('avatar_s107')
        s,k,o=await session(card,1)
        s.npc_controller=SimpleNamespace(key=k,avatar_id=card['id'],iq=5)
        mgr=s.skills_manager
        s.moves={k:'attack',o:'stamina'}
        self.assertTrue(mgr.select_blader_skill(k,1)[0])
        mgr.begin_round([])
        mgr.end_round([])
        s.round+=1
        mgr.states[k].blader_energy=0
        mgr.begin_round([])
        mgr.end_round([])
        self.assertEqual(s.avatar_skill_slots[k],0)
        self.assertFalse(s.ability._avatar_rules_for(k))

    def test_shu_boss_pierce_is_partial_and_conditional(self):
        card=avatar_engine.get_avatar('avatar_s108')
        def run(selected, history):
            a=AI.Fighter('Boss',10000,10000,100,700,100,sp=30,sp_max=30,bey_type='Balance')
            b=AI.Fighter('Player',10000,10000,100,100,100,sp=30,sp_max=30,bey_type='Balance')
            b.avatar_card=card
            b.avatar_skill_slot=selected
            b.level=100
            b.avatar_rule_state={'moves':{'attack':1}}
            a.avatar_rule_state={'moves':history}
            with patch('random.random',return_value=.99):
                result=AI.resolve(a,b,'charge','attack')
            self.assertEqual(b.avatar_rule_pierce,0)
            return result['dmg_to_a']
        self.assertGreater(run(1,{'defense':10}),run(0,{'defense':10}))
        self.assertEqual(run(1,{'attack':10}),run(0,{'attack':10}))

    async def test_picker_descriptions_match_skill_level_and_actual_caps(self):
        card=avatar_engine.get_avatar('avatar_x002')
        s,k,_=await session(card,2,5)
        self.assertIn('44%',s.skills_manager.get_blader_skills(k)[1]['description'])
        self.assertIn('55 Special Gauge',s.skills_manager.get_blader_skills(k)[1]['description'])
        for card in BLADERS:
            for slot,skill in enumerate(card['skills'],1):
                bonuses=skill.get('bonuses',{})
                if bonuses.get('dodge_chance',0) > .05:
                    self.assertIn('Dodge chance increased by 5%.',skill_description(card,slot,5))
                if bonuses.get('multi_hit_extra_hits'):
                    self.assertIn('adds 2 hits',skill_description(card,slot,5))
                if bonuses.get('multi_hit_power_double'):
                    self.assertIn('+10% damage per hit',skill_description(card,slot,5))

    async def test_original_burst_every_authored_rule_branch_in_real_round(self):
        # The newer 135 rule skills have their own exhaustive trigger suite;
        # pin all branches from the eight older Burst cards as well.
        count=0
        for card in BLADERS:
            if card.get('burst_season') or card['rarity']!='Blader':
                continue
            for slot,skill in enumerate(card['skills'],1):
                for rule in skill['rules']:
                    for reverse,level in ((False,1),(True,5)):
                        with self.subTest(card=card['id'],slot=slot,rule=rule,level=level):
                            s,k,o=await session(card,slot,level,reverse)
                            apply_conditions(s,k,o,rule)
                            event=rule['when']
                            if event=='on_low_hp':
                                s.hp[k]=s.max_hp_per_player[k]*.2
                            if event=='on_low_stamina':
                                s.stamina_manager.stamina[k]=25
                            for cond in rule.get('if',[]):
                                if cond['cond']=='counter_at_least':
                                    s.ability.counters[(k,cond['name'])]=cond['value']
                                elif cond['cond']=='behind_on_points':
                                    s.victory_points={k:0,o:1}
                                elif cond['cond']=='gauge_at_least':
                                    s.stamina_manager.gauge[k]=150
                            for op in rule['do']:
                                if op['op'] in ('spend_stacks','reset_counter'):
                                    s.ability.counters[(k,op['name'])]=2
                            mine,foe=('attack','stamina') if event in ('passive','on_low_hp','on_low_stamina') else fixture_moves(rule)
                            self.assertTrue(s.skills_manager.select_blader_skill(k,slot)[0])
                            hits=[]
                            original=s.ability._run_ops
                            def snapshot():
                                return (fingerprint(s,k,o),dict(s.ability.counters),
                                        dict(s.ability.primed_crit),dict(s.ability.crit_chance_bonus),
                                        dict(s.status.ignore_defense_turns))
                            wanted=tuple(op['op'] for op in rule['do'])
                            expected_if=rule.get('if',[])
                            def spy(raw,name,src,dst,move,damage,counter,logs,matchup=''):
                                before=snapshot()
                                result=original(raw,name,src,dst,move,damage,counter,logs,matchup)
                                if (src==k and name==skill['name'] and raw['when']==event
                                        and tuple(op['op'] for op in raw['do'])==wanted
                                        and raw.get('if',[])==expected_if):
                                    hits.append(before!=snapshot() or result!=(damage,counter)
                                        or ('ignore_defense_pct' in wanted and s.ability.pierce_pct(k,s.blades[k])>0))
                                return result
                            with patch.object(s.ability,'_run_ops',side_effect=spy):
                                await round_trace(s,k,o,mine,foe,roll=0 if rule.get('chance') else .99)
                            self.assertTrue(any(hits),hits)
                            count+=1
        self.assertEqual(count,70)
        print('Older Burst rule-branch activations:',count)

    async def test_every_blader_slot_real_round_and_level(self):
        count=Counter()
        for card in BLADERS:
            for slot,skill in enumerate(card['skills'],1):
                for level,reverse in ((1,False),(5,True)):
                    with self.subTest(card=card['id'],slot=slot,level=level):
                        s,k,o=await session(card,slot,level,reverse)
                        mgr=s.skills_manager
                        cost=skill.get('energy_cost',(25,50,75)[slot-1])
                        if card['id']=='avatar_veyrath':
                            import math
                            cost=math.ceil(cost/2)
                        self.assertEqual(mgr.get_blader_skills(k)[slot-1]['cost'],cost)
                        self.assertEqual(s.avatar_cards[k]['_skill_levels'][slot-1],level)
                        self.assertTrue(skill_description(card,slot,level))
                        mgr.states[k].blader_energy=cost-1
                        self.assertFalse(mgr.can_activate_blader_skill(k,slot)[0])
                        mgr.states[k].blader_energy=100
                        self.assertTrue(mgr.select_blader_skill(k,slot)[0])
                        self.assertEqual(mgr.get_blader_energy(k),100-cost)
                        self.assertFalse(mgr.select_blader_skill(k,slot)[0])
                        prior=s.avatar_bonuses[k]
                        actual=[]
                        real_begin=mgr.begin_round
                        def capture(logs):
                            real_begin(logs)
                            actual.append(copy.deepcopy(s.avatar_bonuses[k]))
                        mine='special' if card.get('character')=='tyson' and slot==3 else 'attack'
                        with patch.object(mgr,'begin_round',side_effect=capture):
                            await round_trace(s,k,o,mine,'stamina')
                        self.assertEqual(len(actual),1)
                        p=s._prefetch[k]['profile']
                        expected=avatar_engine.get_battle_bonuses_for_slot(int(k),slot,card=card,profile=p)
                        self.assertEqual(actual[0],expected)
                        self.assertFalse(s.finished)
                        if not card.get('active_battle_skills'):
                            self.assertIsNone(mgr.effect(k,'skill_empower'))
                            await round_trace(s,k,o,'charge','charge')
                            self.assertEqual(s.avatar_bonuses[k],prior)
                            self.assertEqual(s.avatar_skill_slots[k],0)
                        count['slots']+=1
        self.assertEqual(len(BLADERS),101)
        self.assertEqual(count['slots'],606)
        print('Full Blader roster round activations:',count['slots'])


if __name__=='__main__': unittest.main()
