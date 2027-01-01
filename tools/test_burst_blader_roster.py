"""Burst expansion: validate authored skills through complete BattleSession rounds."""
import copy
import math
import unittest
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tools import sim_story as H
from cogs.avatar.avatar_engine import avatar_engine
from cogs.avatar.avatar_progress import slugify
from cogs.avatar import avatar_shop as SHOP
from cogs.avatar.avatar_scaling import scaled_card
from cogs.avatar.avatar_skill_display import skill_description
from cogs.abilities.ability_engine import TRIGGERS, AbilityEngine
from cogs.battle.boss import boss_ai as AI
from tools.test_repeated_battle_audit import round_trace

avatar_engine.load()
NEW = [a for a in avatar_engine.get_all_avatars() if a.get('burst_season')]


def signature(skill):
    # A skill must differ in its actual trigger, condition, operation, stat or
    # target, not merely in its displayed name or numeric magnitude.
    def gate(c):
        return (c['cond'], c.get('value') if isinstance(c.get('value'), str) else '')
    return tuple(sorted((r['when'], tuple(sorted(map(gate, r.get('if', [])))),
                         tuple(sorted((op['op'], op.get('stat', ''), str(op.get('steal', '')),
                                       op.get('based_on', ''), tuple(map(gate, op.get('_if', []))))
                                      for op in r['do']))) for r in skill.get('rules', [])))


def fixture_moves(rule):
    event = rule['when']
    pair = {
        'on_attack_win': ('attack', 'stamina'),
        'on_attack_loss': ('attack', 'defense'),
        'on_attack_mirror': ('attack', 'attack'),
        'on_defense_win': ('defense', 'attack'),
        'on_defense_loss': ('defense', 'stamina'),
        'on_stamina_win': ('stamina', 'defense'),
        'on_any_win': ('attack', 'stamina'),
        'on_any_loss': ('attack', 'defense'),
        'on_charge': ('charge', 'charge'),
        'on_mirror': ('attack', 'attack'),
        'on_special': ('special', 'charge'),
        'on_defend': ('defense', 'attack'),
    }[event]
    mine, foe = pair
    for cond in rule.get('if', []):
        if cond['cond'] == 'my_move_is':
            mine = cond['value']
            if event == 'on_mirror':
                foe = mine
        if cond['cond'] == 'incoming_move_is':
            foe = cond['value']
    return mine, foe


def apply_conditions(s, key, other, rule):
    # Set genuine state, never stub the condition or effect interpreter.
    # Reserve a wide bar so resource caps or type effects cannot hide the skill.
    for k in (key, other):
        s.max_hp_per_player[k] = 20000
        s.hp[k] = 10000
        s.stamina_manager.max_stamina[k] = 100
        s.stamina_manager.stamina[k] = 50
        s.stability_manager.max[k] = 1000
        s.stability_manager.stability[k] = 500
        s.stamina_manager.gauge[k] = 40
    s.round = 6
    s.move_counts = {key: {'attack': 1, 'defense': 1, 'stamina': 1}, other: {}}
    s.blades[key]['spin_direction'] = 'Left'
    s.blades[other]['spin_direction'] = 'Right'
    conditions = rule.get('if', []) + [c for op in rule['do'] for c in op.get('_if', [])]
    for cond in conditions:
        name, val = cond['cond'], cond.get('value')
        who = other if name.startswith('enemy_') else key
        if name in ('hp_below_pct', 'enemy_hp_below_pct'):
            s.hp[who] = math.floor(s.max_hp_per_player[who] * (val - .12))
        if name in ('hp_above_pct', 'enemy_hp_above_pct'):
            s.hp[who] = math.floor(s.max_hp_per_player[who] * min(.94, val + .12))
        if name in ('stamina_below_pct', 'enemy_stamina_below_pct'):
            s.stamina_manager.stamina[who] = 100 * (val - .10)
        if name in ('stamina_above_pct', 'enemy_stamina_above_pct'):
            s.stamina_manager.stamina[who] = 100 * min(.95, val + .15)
        if name in ('stability_below_pct', 'enemy_stability_below_pct'):
            s.stability_manager.stability[who] = 1000 * (val - .10)
        if name in ('stability_above_pct', 'enemy_stability_above_pct'):
            s.stability_manager.stability[who] = 1000 * min(.96, val + .15)
        if name == 'enemy_type_is': s.blades[other]['type'] = val.title()
        if name == 'enemy_spin_is': s.blades[other]['spin_direction'] = val
        if name == 'round_below': s.round = max(1, val-2)
        if name == 'round_at_least': s.round = max(s.round, val)
        if name == 'enemy_most_used_move_is': s.move_counts[other] = {val: 10}
        if name == 'gauge_below': s.stamina_manager.gauge[key] = max(0,val - 60)
    if any(op['op'] == 'cleanse' for op in rule['do']):
        s.status.add_buff(key, 'defense', -12, 3)


def fingerprint(s, key, other):
    return (dict(s.hp), dict(s.stamina_manager.stamina),
            dict(s.stamina_manager.gauge), dict(s.stability_manager.stability),
            copy.deepcopy(s.status.active_buffs), dict(s.status.shield_hp),
            dict(s.ability.primed_hit_bonus))


async def build(card, slot, reverse, level, rule):
    actor, target = ('102', '101') if reverse else ('101', '102')
    # Real session creation, equipped card loading, energy and AbilityEngine.
    # neutral stat fixture avoids another Bey's on-hit RNG masking the result.
    raw = dict(name='Burst skill fixture', type='Balance', spin_direction='Right',
               stats=dict(hp=100,attack=100,defense=100,stamina=100,special=100), abilities=[],
               special_move=dict(name='Test Special', hits=1, damage_per_hit=90))
    for uid, k in ((101,'101'),(102,'102')):
        avatar = {'cards': {card['id']: {'level': 5, 'skills': {
            slugify(card['skills'][slot-1]['name']): 5}}}} if level == 100 and k == actor else {}
        H.seed_profile(uid, equipped_avatar=card['id'] if k == actor else None,
                       avatar_inventory=[card['id']] if k == actor else [], avatar=avatar)
    s = await H.BattleSession.create(None,H.FakeChannel(),H.FakePlayer(101,'A'),H.FakePlayer(102,'B'),
                  copy.deepcopy(raw), copy.deepcopy(raw), payout=False, bey_level=level)
    s.type_gimmicks.rng = lambda: .99
    apply_conditions(s, actor, target, rule)
    s.skills_manager.states[actor].blader_energy = 100
    return s, actor, target


class BurstRosterTests(unittest.IsolatedAsyncioTestCase):
    def test_roster_unique(self):
        self.assertEqual(Counter(a['burst_season'] for a in NEW), {1:10,2:17,3:18})
        self.assertEqual(len(NEW),45)
        names = set()
        signatures = {signature(s) for a in avatar_engine.get_all_avatars()
                      if not a.get('burst_season') for s in a.get('skills', []) if s.get('rules')}
        for card in NEW:
            self.assertEqual(len(card['skills']),3)
            if card['id'] not in ('avatar_s305','avatar_s309','avatar_s318'):
                self.assertTrue(card['image'], card['name'])
            if card['image']:
                from utils.avatar_info_card import _art
                if not card['image'].startswith(('https://', 'http://')):
                    self.assertTrue((Path(__file__).resolve().parents[1] / card['image']).is_file())
                    self.assertIsNotNone(_art(card['image']), card['name'])
            self.assertEqual(card['rarity'],'Blader')
            self.assertEqual(card['bonuses']['hp_percent'],0)
            for slot,skill in enumerate(card['skills'],1):
                self.assertNotIn(skill['name'],names)
                names.add(skill['name'])
                self.assertEqual(skill['energy_cost'], (25,50,75)[slot-1])
                sig = signature(skill)
                self.assertNotIn(sig,signatures,(card['name'],skill['name'],sig))
                signatures.add(sig)
                for rule in skill['rules']:
                    self.assertIn(rule['when'],TRIGGERS)
                    self.assertTrue(rule['do'])
                self.assertTrue(skill_description(card,slot,5))
        self.assertEqual(len(names),135)

    def test_upgraded_character_forms(self):
        variants = {
            'avatar_s216': 'avatar_s108',
            'avatar_s217': 'avatar_s108',
            'avatar_s317': next(a['id'] for a in avatar_engine.get_all_avatars() if a['name'] == 'Valt Aoi'),
            'avatar_s318': 'avatar_s217',
            'avatar_s319': 'avatar_s109',
            'avatar_s320': 'avatar_s201',
            'avatar_s321': 'avatar_s304',
        }
        for variant_id, base_id in variants.items():
            variant, base = avatar_engine.get_avatar(variant_id), avatar_engine.get_avatar(base_id)
            self.assertNotEqual(variant['id'], base['id'])
            for stat in ('attack', 'defence', 'stamina', 'stability'):
                for kind in ('flat', 'percent'):
                    field = f'{stat}_{kind}'
                    self.assertGreaterEqual(variant['bonuses'][field], base['bonuses'][field], (variant['name'],field))
            self.assertGreater(variant['bonuses']['hp_flat'], base['bonuses']['hp_flat'])
            self.assertEqual(variant['bonuses']['hp_percent'],0)
            self.assertGreater(variant['bonuses']['attack_flat'], base['bonuses']['attack_flat'])

    def test_combined_burst_pool(self):
        shop=SHOP.AvatarShop(SimpleNamespace())
        rarity=shop._build_rarity_map(['Blader'])
        chosen=[]
        pack='burst'
        with patch.object(SHOP.random,'choice',side_effect=lambda values: chosen.extend(values) or values[0]):
            picked=SHOP._pull_from_pool(pack,SHOP.PACK_POOL[pack],rarity,SHOP.PACK_GUARANTEE[pack])
        self.assertEqual(picked['rarity'],'Blader')
        self.assertEqual(len(chosen),53)
        self.assertEqual(len({a['id'] for a in chosen}),53)
        self.assertEqual(Counter(a.get('burst_season',1) for a in chosen), {1:18,2:17,3:18})
        self.assertEqual(SHOP.PACK_PRICE[pack],150000)
        self.assertEqual(SHOP.PACK_DISPLAY[pack],'Beyblade Burst Pack')
        self.assertEqual(SHOP.PACK_PULLS[pack],1)
        self.assertNotIn(pack,SHOP.PACK_REQUIRES)
        for old in ('season1','season2','season3'):
            for table in (SHOP.PACK_POOL,SHOP.PACK_DISPLAY,SHOP.PACK_PRICE,SHOP.PACK_PULLS,SHOP.PACK_GUARANTEE):
                self.assertNotIn(old,table)
        for pack in ('common','rare','epic','legendary','mlbb','bit_beast','original'):
            self.assertNotIn('Blader',SHOP.PACK_POOL[pack])

    async def test_real_all_skills(self):
        fired=0
        for card in NEW:
            for slot,skill in enumerate(card['skills'],1):
                for rule in skill['rules']:
                    for reverse,level in ((False,1),(True,100)):
                        with self.subTest(card=card['name'],skill=skill['name'],reverse=reverse,level=level):
                            s,key,other=await build(card,slot,reverse,level,rule)
                            self.assertEqual(s.ability._avatar_rules_for(key),[])
                            self.assertEqual(s.skills_manager.get_blader_skills(key)[slot-1]['cost'],skill['energy_cost'])
                            self.assertEqual(s.avatar_cards[key]['_skill_levels'][slot-1],5 if level==100 else 1)
                            ok,reason=s.skills_manager.select_blader_skill(key,slot)
                            self.assertTrue(ok,reason)
                            self.assertEqual(s.skills_manager.states[key].blader_energy,100-skill['energy_cost'])
                            pulses=[]
                            original=s.ability._run_ops
                            def spy(rule_arg, name, src, dst, move, damage, counter, logs, matchup=''):
                                before=fingerprint(s,src,dst)
                                out=original(rule_arg,name,src,dst,move,damage,counter,logs,matchup)
                                if rule_arg.get('_avatar') and src==key and name==skill['name']:
                                    pulses.append((rule_arg['when'],out!=(damage,counter) or before!=fingerprint(s,src,dst)))
                                return out
                            mine,foe=fixture_moves(rule)
                            with patch.object(s.ability,'_run_ops',side_effect=spy):
                                await round_trace(s,key,other,mine,foe)
                            self.assertTrue(any(event==rule['when'] for event,_ in pulses),pulses)
                            self.assertTrue(any(event==rule['when'] and changed for event,changed in pulses),pulses)
                            self.assertFalse(s.finished)
                            fired+=1
                            # The skill's active window is two rounds, not permanent.
                            s.hp.update({key:10000,other:10000})
                            s.stamina_manager.stamina.update({key:50,other:50})
                            await round_trace(s,key,other,'charge','charge')
                            await round_trace(s,key,other,'charge','charge')
                            self.assertEqual(s.ability._avatar_rules_for(key),[])
        self.assertEqual(fired,270)
        print('Real skill activations with observed changes:',fired)

    async def test_all_legacy_boss_skill_rules_execute(self):
        # Old boss co-op uses the shared rule interpreter through RuleBridge.
        # Test every authored condition with a real resolve(), not just a mock
        # call to the compiler. The card is selected via the older boss API.
        total=0
        original=AbilityEngine._run_ops
        for card in NEW:
            for slot,skill in enumerate(card['skills'],1):
                rule=skill['rules'][0]
                with self.subTest(card=card['name'],skill=skill['name']):
                    s,key,other=await build(card,slot,False,1,rule)
                    def fighter(k, equipped):
                        return AI.Fighter(k,s.hp[k],s.max_hp_per_player[k],100,100,100,
                            sp=s.stamina_manager.stamina[k], sp_max=100,
                            gauge=150 if k==key and rule['when']=='on_special' else s.stamina_manager.gauge[k],
                            stability=s.stability_manager.stability[k],max_stability=1000,
                            bey_type=s.blades[k]['type'],combat_round=s.round-1,
                            ability_blade={'spin_direction':s.blades[k]['spin_direction']},
                            avatar_card=card if equipped else {},avatar_skill_slot=slot if equipped else 0,
                            avatar_rule_state={'moves':copy.deepcopy(s.move_counts[k])})
                    actor,foe=fighter(key,True),fighter(other,False)
                    hits=[]
                    def spy(engine, raw,name,src,dst,move,damage,counter,logs,matchup=''):
                        out=original(engine,raw,name,src,dst,move,damage,counter,logs,matchup)
                        if raw.get('_avatar') and name==skill['name']:
                            hits.append(raw['when'])
                        return out
                    mine,reply=fixture_moves(rule)
                    if reply=='special':foe.gauge=150
                    with patch.object(AbilityEngine,'_run_ops',autospec=True,side_effect=spy),patch('random.random',return_value=.99):
                        AI.resolve(actor,foe,mine,reply)
                    self.assertIn(rule['when'],hits)
                    total+=1
        self.assertEqual(total,135)
        print('Legacy boss ability activations:',total)

    def test_legacy_compatible_spin_and_shields(self):
        free=next(a for a in NEW if a['name']=='Free De La Hoya')
        actor=AI.Fighter('Free',1000,1000,100,100,100,sp=5,sp_max=20,bey_type='Stamina',
                 avatar_card=free,avatar_skill_slot=1,ability_blade={'spin_direction':'Left'})
        enemy=AI.Fighter('Opponent',1000,1000,100,100,100,sp=10,sp_max=20,bey_type='Balance',
                 ability_blade={'spin_direction':'Right'})
        with patch('random.random',return_value=.99):
            result=AI.resolve(actor,enemy,'attack','attack')
        self.assertTrue(any('Nothing Break' in line for line in result['gimmicks']))
        from cogs.battle.boss.avatar_rule_adapter import RuleBridge
        shasa=next(a for a in NEW if a['name']=='Shasa Guten')
        actor=AI.Fighter('Shasa',1000,1000,100,100,100,sp=10,sp_max=20,bey_type='Balance',
                         avatar_card=shasa,avatar_skill_slot=1)
        bridge=RuleBridge({'a':actor,'b':enemy},{'a':'charge','b':'charge'})
        bridge.begin()
        self.assertGreater(bridge.context.status.get_shield('a'),0)
        amount=bridge.context.status.get_shield('a')
        self.assertEqual(bridge.absorb('a',100),100-amount)
        self.assertEqual(bridge.context.status.get_shield('a'),0)


if __name__=='__main__': unittest.main()
