"""Regression audit through real BattleSession rounds and owned stat pipelines."""
import copy
import math
import unittest
from dataclasses import replace
from unittest.mock import patch

from tools import sim_story as H
from cogs.avatar import NULL_BONUSES
from cogs.battle.battle import _apply_parts
from cogs.battle.purification import effective_stats
from cogs.battle.damage_rules import calc_damage
from utils import bey_levels as BL


async def session(name, enemy='Victory Valkyrie', *, level=100, reverse=False,
                  avatar=False, parts=False):
    names = [name, enemy]
    if reverse:
        names.reverse()
    blades = []
    for uid, bey in zip((101, 102), names):
        raw = copy.deepcopy(bey if isinstance(bey, dict) else H.get_beyblade(bey))
        bey = raw['name']
        profile = H.seed_profile(uid, blade=bey, inventory=[raw if raw.get('custom') else bey],
            bey_progress={bey: {'xp': BL.xp_for_level(level),
                               'ivs': dict.fromkeys(BL.STATS, 0)}},
            equipped_avatar='avatar_x002' if avatar else None,
            avatar_skill={'avatar_x002': 1}, avatar_energy=100)
        # Use the real component equipment resolver, including default parts.
        if parts:
            if not raw.get('custom'):
                from utils.bey_components import reconcile, equip
                profile['parts'] = ['Destroy Driver']
                reconcile(profile)
                equip(profile, 'Destroy Driver')
                H.STORE.put_one(uid, profile)
            raw = _apply_parts(raw, profile)
        blades.append(raw)
    s = await H.BattleSession.create(None, H.FakeChannel(),
        H.FakePlayer(101, 'A'), H.FakePlayer(102, 'B'), *blades,
        payout=False, avatars_enabled=avatar, bey_level=None if parts else level)
    s.type_gimmicks.rng = lambda: .99
    actor, target = ('102', '101') if reverse else ('101', '102')
    # Resource reserves let repeated sequences complete without ring-out.
    # Authored stats, levels, HP pools, skills and forms remain real.
    for key in (actor, target):
        s.stability_manager.stability[key] = s.stability_manager.max[key] = 1000
        s.stamina_manager.stamina[key] = s.stamina_manager.max_stamina[key] = 100
    return s, actor, target


async def round_trace(s, actor, target, move, reply, *, roll=.99):
    s.moves = {actor: move, target: reply}
    start = len(s.channel.sent)
    before = dict(s.hp)
    resources = {'stamina': dict(s.stamina_manager.stamina),
                 'stability': dict(s.stability_manager.stability),
                 'gauge': dict(s.stamina_manager.gauge)}
    stats = {k: effective_stats(s, k) for k in (actor, target)}
    resolve_pair = s.attack_manager.resolve_pair
    def record_pair(*args, **kwargs):
        stats[args[0]] = dict(args[6])
        stats[args[1]] = dict(args[7])
        return resolve_pair(*args, **kwargs)
    s.stamina_manager.gauge[actor] = 150 if move == 'special' else s.stamina_manager.gauge[actor]
    with patch('random.random', return_value=roll), patch.object(s.attack_manager, 'resolve_pair', side_effect=record_pair):
        await s._BattleSession__resolve_round_body()
    logs = []
    for message in s.channel.sent[start:]:
        embed = message.get('embed')
        if embed and embed.description:
            logs.append(embed.description)
    return {'round': s.round - 1, 'stats': stats, 'hp_before': before,
            'hp_after': dict(s.hp), 'damage': dict(s.attack_manager.committed_damage),
            'stacks': dict(s.ability.counters), 'cooldowns': dict(s.ability.cooldowns),
            'avatar_hit_counts': dict(getattr(s, '_avatar_hit_counts', {})),
            'resources_before': resources,
            'resources_after': {'stamina': dict(s.stamina_manager.stamina),
                                'stability': dict(s.stability_manager.stability),
                                'gauge': dict(s.stamina_manager.gauge)},
            'durations': {k: s.status.snapshot(k) for k in (actor, target)},
            'buffs': copy.deepcopy(s.status.active_buffs), 'logs': '\n'.join(logs)}


class RepeatedBattleAudit(unittest.IsolatedAsyncioTestCase):
    async def test_wyvern_wall_and_afterburn_actual_hits(self):
        # Same level, opponent and action for the real ability-enabled and
        # ability-free stock profiles. No stat, type or damage formula edits.
        for reverse in (False, True):
            wild = copy.deepcopy(H.get_beyblade("Wild Wyvern"))
            wild["abilities"], wild["ability"] = [], {}
            s,a,e = await session("Wild Wyvern", reverse=reverse)
            c,b,f = await session(wild, reverse=reverse)
            x = await round_trace(s,a,e,"charge","attack")
            y = await round_trace(c,b,f,"charge","attack")
            base = y['hp_before'][b]-y['hp_after'][b]
            actual = x['hp_before'][a]-x['hp_after'][a]
            self.assertEqual(actual,base-math.floor(base*.14))
            self.assertEqual(x['hp_before'][e]-x['hp_after'][e],math.ceil(actual*.20))
            for roll, expected in ((.99,0),(0,4.5)):
                with self.subTest(reverse=reverse,roll=roll):
                    jet = copy.deepcopy(H.get_beyblade("Jet Wyvern"))
                    jet["abilities"], jet["ability"] = [], {}
                    s,a,e = await session("Jet Wyvern", reverse=reverse)
                    c,b,f = await session(jet, reverse=reverse)
                    x = await round_trace(s,a,e,"special","charge",roll=roll)
                    y = await round_trace(c,b,f,"special","charge",roll=roll)
                    self.assertAlmostEqual(y['resources_after']['stamina'][f]-x['resources_after']['stamina'][e],expected)
                    self.assertEqual(s.ability.counters.get((a,'afterburn'),0),int(expected/1.5))
                    self.assertEqual(s.ability.counters.get((a,'jet_pierce_ready'),0),1)
                    self.assertEqual(s.status.get_duration('ignore_defense_turns',a),0)
                    await round_trace(s,a,e,'charge','charge')
                    self.assertEqual(s.ability.counters.get((a,'jet_pierce_ready'),0),1)
                    # The actual next normal Attack spends the charge once;
                    # neither a non-Attack turn nor the next Special can.
                    await round_trace(s,a,e,'special','charge',roll=.99)
                    self.assertEqual(s.ability.counters.get((a,'afterburn'),0),0)
                    self.assertEqual(s.ability.counters.get((a,'jet_pierce_ready'),0),1)
                    x = await round_trace(s,a,e,'attack','charge')
                    self.assertEqual(s.ability.counters.get((a,'jet_pierce_ready'),0),0)
                    self.assertIn('Defense Pierce granted',x['logs'])
                    self.assertEqual(s.status.get_duration('ignore_defense_turns',a),0)
                    y = await round_trace(s,a,e,'attack','charge')
                    self.assertNotIn('Defense Pierce granted',y['logs'])

    async def test_jet_pierce_uses_attack_not_special_and_preserves_legacy_boss(self):
        from cogs.battle.boss.blade_abilities import BladeKit
        jet = copy.deepcopy(H.get_beyblade("Jet Wyvern"))
        old = copy.deepcopy(jet)
        for ab in [old['ability'], old['abilities'][0]]:
            ab.pop('rules',None)
        self.assertEqual({k:v for k,v in vars(BladeKit(jet)).items() if k!='blade'},
                         {k:v for k,v in vars(BladeKit(old)).items() if k!='blade'})
        ctrl = copy.deepcopy(jet)
        ctrl['abilities'], ctrl['ability'] = [], {}
        for reverse in (False, True):
            s,a,e = await session(jet,'Variant Lucifer',reverse=reverse)
            c,b,f = await session(ctrl,'Variant Lucifer',reverse=reverse)
            # Both Specials use ordinary mitigation; next normal Attack
            # alone with the banked pierce is stronger than the control.
            x = await round_trace(s,a,e,'special','charge',roll=.99)
            y = await round_trace(c,b,f,'special','charge',roll=.99)
            self.assertEqual(x['damage'][a],y['damage'][b])
            await round_trace(s,a,e,'charge','charge')
            await round_trace(c,b,f,'charge','charge')
            x = await round_trace(s,a,e,'attack','charge')
            y = await round_trace(c,b,f,'attack','charge')
            self.assertGreater(x['damage'][a],y['damage'][b])
            x = await round_trace(s,a,e,'attack','charge')
            y = await round_trace(c,b,f,'attack','charge')
            self.assertEqual(x['damage'][a],y['damage'][b])

    async def test_jet_supersonic_barrier_is_second_ability_and_reflects_actual_hp(self):
        jet = copy.deepcopy(H.get_beyblade('Jet Wyvern'))
        self.assertEqual([ab['name'] for ab in jet['abilities']], ['Afterburn Blitz','Supersonic Barrier'])
        ctrl = copy.deepcopy(jet)
        ctrl['abilities'] = ctrl['abilities'][:1]
        for level in (1,50,100):
            for reverse in (False,True):
                for move in ('attack','special'):
                    with self.subTest(level=level,reverse=reverse,move=move):
                        s,a,e=await session(jet, level=level,reverse=reverse)
                        c,b,f=await session(ctrl,level=level,reverse=reverse)
                        x=await round_trace(s,e,a,move,'charge')
                        y=await round_trace(c,f,b,move,'charge')
                        base=y['hp_before'][b]-y['hp_after'][b]
                        actual=x['hp_before'][a]-x['hp_after'][a]
                        # Normal Defense-type mitigation and final integer HP
                        # rounding can differ by 1–2 points versus scaling an
                        # already-rounded control hit. The log must confirm the
                        # actual 20% operation on each hit.
                        self.assertLessEqual(abs(actual-base*.80),2)
                        self.assertIn('damage reduced by 20%',x['logs'])
                        # Victory Valkyrie's 16 equal Special hits individually
                        # round reflected damage up, as the existing engine does.
                        hits=16 if move=='special' else 1
                        self.assertEqual(x['hp_before'][e]-x['hp_after'][e],hits*math.ceil(actual/hits*.24))
        for mode in ('disabled','shield','dodge'):
            s,a,e=await session(jet)
            c,b,f=await session(ctrl)
            roll=.99
            if mode=='disabled':
                s.ability.ability_2_disabled[a]=True
            elif mode=='shield':
                s.status.add_shield(a,100000)
            else:
                s.avatar_bonuses[a]=replace(NULL_BONUSES,dodge_chance=1)
                roll=0
            x=await round_trace(s,e,a,'attack','charge',roll=roll)
            self.assertEqual(x['hp_before'][e]-x['hp_after'][e],0)
            if mode=='disabled':
                y=await round_trace(c,f,b,'attack','charge')
                self.assertEqual(x['hp_before'][a]-x['hp_after'][a],y['hp_before'][b]-y['hp_after'][b])
            else:
                self.assertEqual(x['hp_before'][a]-x['hp_after'][a],0)

    async def test_jet_afterburn_blocked_special_does_not_drain(self):
        for blocked in ('shield','dodge'):
            s,a,e = await session('Jet Wyvern')
            if blocked == 'shield':
                s.status.add_shield(e, 100000)
            else:
                s.avatar_bonuses[e] = replace(NULL_BONUSES,dodge_chance=1)
            trace = await round_trace(s,a,e,'special','charge',roll=0)
            self.assertEqual(trace['damage'][a],0)
            self.assertEqual(s.ability.counters.get((a,'afterburn'),0),0)
            self.assertNotIn('drained 1.5 stamina',trace['logs'])

    async def test_janus_amplified_partial_pierce_does_not_zero_defense(self):
        import itertools
        for reverse, level, avatar, parts in itertools.product((False, True), (1, 100), (False, True), (False, True)):
            with self.subTest(reverse=reverse, level=level, avatar=avatar, parts=parts):
                s, a, e = await session('Janus Bahamut', reverse=reverse,
                    level=level, avatar=avatar, parts=parts)
                self.assertEqual(effective_stats(s, a)['level'], level)
                for _ in range(4):
                    await round_trace(s, a, e, 'attack', 'defense')
                await round_trace(s, a, e, 'special', 'charge')
                trace = await round_trace(s, a, e, 'attack', 'charge')
                attacker, defender = trace['stats'][a], dict(trace['stats'][e])
                defender['defense'] = max(1, min(defender['defense'], attacker['attack']))
                raw, *_ = calc_damage('attack', attacker, defender, s.blades[a], 'charge')
                expected = math.floor(raw + math.ceil(raw * .30))
                self.assertEqual(trace['damage'][a], min(trace['hp_before'][e], expected), trace)
                self.assertEqual(trace['hp_before'][e] - trace['hp_after'][e], trace['damage'][a])

    async def test_victory_valkyrie_energy_and_victory_rush(self):
        for level in (1, 50, 100):
            for reverse in (False, True):
                with self.subTest(level=level, reverse=reverse):
                    s, a, e = await session('Victory Valkyrie', 'Draciel G',
                                            level=level, reverse=reverse)
                    s.hp[e] = s.max_hp_per_player[e] = 100000
                    base = s.blades[a]['stats']['attack']
                    per = round(base * .05)
                    for i in range(1, 5):
                        trace = await round_trace(s, a, e, 'attack', 'charge')
                        self.assertEqual(s.ability.counters[a, 'energy'], i)
                        self.assertEqual(s.status.get_buff_bonus(a, 'attack'), per * i)
                        self.assertNotIn('20% DEF ignored', trace['logs'])
                    trace = await round_trace(s, a, e, 'attack', 'charge')
                    self.assertEqual(s.ability.counters[a, 'energy'], 4)
                    self.assertEqual(s.status.get_buff_bonus(a, 'attack'), per * 4)
                    self.assertIn('20% DEF ignored', trace['logs'])
                    self.assertEqual(s.ability.attack_defense_pierce_pct(a, s.blades[a]), 20)
                    # Draciel's native defense still applies, so probe the
                    # same full battle with ability 2 disabled for comparison.
                    s.ability.ability_2_disabled[a] = True
                    plain = await round_trace(s, a, e, 'attack', 'charge')
                    self.assertGreater(trace['damage'][a], plain['damage'][a])
                    self.assertNotIn('20% DEF ignored', plain['logs'])
                    self.assertEqual(s.ability.attack_defense_pierce_pct(a, s.blades[a]), 0)
                    plain_special = await round_trace(s, a, e, 'special', 'charge')
                    self.assertNotIn('Victory Rush', plain_special['logs'])
                    s.ability.ability_2_disabled[a] = False
                    boosted = await round_trace(s, a, e, 'special', 'charge')
                    self.assertIn('16-hit barrage', boosted['logs'])
                    self.assertIn('Victory Rush', boosted['logs'])
                    self.assertGreater(boosted['damage'][a], plain_special['damage'][a])
                    self.assertNotIn('20% DEF ignored', boosted['logs'])
                    self.assertAlmostEqual(s.ability.crit_chance_bonus[a], .2)
                    self.assertEqual(s.ability.counters[a, 'energy'], 4)

    async def test_one_special_is_one_master_win(self):
        for reverse in (False, True):
            s, a, e = await session('Master Diabolos', reverse=reverse, level=1)
            await round_trace(s, a, e, 'special', 'charge')
            self.assertEqual(s.ability.counters[a, 'master'], 1)
            self.assertEqual(s.ability.counters[a, 'master_def'], 1)

    async def test_passive_star_grows_once_per_round_during_special(self):
        s, a, e = await session('Aetherion Drakos org', level=1)
        await round_trace(s, a, e, 'special', 'charge')
        self.assertEqual(s.ability.counters[a, 'stars'], 1)

    async def test_dodged_cobalt_hit_does_not_heal(self):
        for reverse in (False, True):
            s, a, e = await session('Cobalt Dragoon', level=1, reverse=reverse)
            s.avatar_bonuses[e] = replace(NULL_BONUSES, dodge_chance=1)
            s.hp[a] -= 100
            trace = await round_trace(s, a, e, 'attack', 'charge', roll=0)
            self.assertEqual(trace['damage'][a], 0)
            self.assertEqual(trace['hp_after'][a], trace['hp_before'][a], trace)
            self.assertNotIn('Lifesteal', trace['logs'])

    async def test_blocked_or_dodged_blood_hits_do_not_bank_stacks(self):
        for reverse in (False, True):
            for level in (1, 100):
                for block in ('shield', 'dodge', 'kinetic'):
                    for move in ('attack', 'special'):
                        if block == 'kinetic' and move == 'special':
                            continue  # Kinetic mitigates Specials; it doesn't nullify them.
                        with self.subTest(reverse=reverse, level=level, block=block, move=move):
                            s, a, e = await session('Blood Dragon', 'Draciel G', level=level, reverse=reverse)
                            if block == 'shield':
                                s.status.add_shield(e, 100000)
                            elif block == 'dodge':
                                s.avatar_bonuses[e] = replace(NULL_BONUSES, dodge_chance=1)
                            else:
                                s.type_gimmicks.forced.add((e, 'kinetic_counter'))
                            for _ in range(4):
                                trace = await round_trace(s, a, e, move, 'defense' if block == 'kinetic' else 'charge', roll=0 if block == 'dodge' else .99)
                                self.assertEqual(trace['damage'][a], 0)
                                self.assertEqual(s.ability.counters.get((a, 'unstable'), 0), 0)
                            self.assertEqual(s.status.get_buff_bonus(a, 'attack'), 0)

    async def test_real_successful_blood_hits_keep_authored_stack_cap(self):
        for reverse in (False, True):
            s, a, e = await session('Blood Dragon', level=1, reverse=reverse)
            s.hp[e] = s.max_hp_per_player[e] = 10000
            for _ in range(5):
                s.stamina_manager.stamina[a] = 20
                await round_trace(s, a, e, 'attack', 'defense')
            self.assertEqual(s.ability.counters[a, 'unstable'], 5)
            s.stamina_manager.stamina[a] = 20
            await round_trace(s, a, e, 'special', 'charge')
            self.assertEqual(s.ability.counters[a, 'unstable'], 7)
            for _ in range(3):
                s.stamina_manager.stamina[a] = 20
                await round_trace(s, a, e, 'attack', 'charge')
            self.assertEqual(s.ability.counters[a, 'unstable'], 10)
            self.assertEqual(s.status.get_buff_bonus(a, 'attack'), 80)

    async def test_cure_special_pierce_and_rule_cooldown_are_scoped(self):
        for name in ('Cure Black', 'Cure White'):
            for reverse in (False, True):
                s, a, e = await session(name, level=1, reverse=reverse)
                self.assertEqual(s.ability.pierce_pct(a, s.blades[a]), 0)
                s.hp[a] -= 100
                traces = [await round_trace(s, a, e, 'special', 'charge') for _ in range(5)]
                healed = [t['hp_after'][a] - t['hp_before'][a] for t in traces]
                recovery = 8 if name == 'Cure Black' else 12
                self.assertEqual(healed, [recovery, 0, 0, 0, recovery])
                self.assertEqual(s.ability.pierce_pct(a, s.blades[a]), 0)

    async def test_blocked_avatar_hit_does_not_advance_nth_strike(self):
        for reverse in (False, True):
            s, a, e = await session('Victory Valkyrie', 'Spriggan Requiem', level=1, reverse=reverse)
            s.avatar_bonuses[a] = replace(NULL_BONUSES, nth_hit_interval=2, nth_hit_attack_percent=.5)
            s.avatar_bonuses[e] = replace(NULL_BONUSES, dodge_chance=1)
            for _ in range(4):
                await round_trace(s, a, e, 'attack', 'charge', roll=0)
            self.assertEqual(s._avatar_hit_counts.get(a, 0), 0)
            s.avatar_bonuses[e] = NULL_BONUSES
            first = await round_trace(s, a, e, 'attack', 'charge')
            second = await round_trace(s, a, e, 'attack', 'charge')
            self.assertEqual(s._avatar_hit_counts[a], 2)
            self.assertNotIn('every 2th strike', first['logs'])
            self.assertIn('every 2th strike', second['logs'])

    async def test_silence_disables_janus_passive_pierce(self):
        for reverse in (False, True):
            s, a, e = await session('Janus Bahamut', level=100, reverse=reverse)
            s.status.silenced_turns[a] = 3
            trace = await round_trace(s, a, e, 'attack', 'defense')
            self.assertEqual(s.ability.pierce_pct(a, s.blades[a]), 0)
            self.assertNotIn('Defense Pierce', trace['logs'])

    async def test_custom_loss_growth_and_shatter_respect_cooldown_and_duration(self):
        from utils.custom_bey import build
        import itertools
        custom = build('Loss Audit', 'Attack', 100, 100, 100, 95,
            ['attack_growth', 'defense_shatter'], 'Strike', 120, 'none',
            'https://example.com/bey.png', ['attack_loss', 'attack_loss'])
        for level, reverse, avatar, parts in itertools.product((1, 100), (False, True), (False, True), (False, True)):
            with self.subTest(level=level, reverse=reverse, avatar=avatar, parts=parts):
                s, a, e = await session(custom, level=level, reverse=reverse, avatar=avatar, parts=parts)
                for _ in range(5):
                    s.stamina_manager.stamina[a] = 20
                    trace = await round_trace(s, a, e, 'attack', 'defense')
                    self.assertGreater(effective_stats(s, e)['defense'], 0)
                self.assertEqual(s.ability.counters[a, 'custom_attack_growth'], 2)
                self.assertEqual(s.status.get_buff_bonus(a, 'attack'), 6)  # Balanced preset: +3 per stack.
                # Advance through the next-round debuff lifetime.
                for _ in range(3):
                    await round_trace(s, a, e, 'charge', 'charge')
                self.assertEqual(s.status.get_buff_bonus(e, 'defense'), 0)

    async def test_inactive_adapters_preserve_critical_formula_precision(self):
        s, a, e = await session('Victory Valkyrie', 'Blood Dragon', level=100)
        s.blades[a]['abilities'] = []
        s.ability._compiled.clear()
        s.type_gimmicks.forced.add((a, 'critical_strike'))
        before = effective_stats(s, a), effective_stats(s, e)
        raw, *_ = calc_damage('attack', *before, s.blades[a], 'charge')
        trace = await round_trace(s, a, e, 'attack', 'charge')
        self.assertEqual(trace['damage'][a], math.floor(raw * 2))

    async def test_counter_dependent_hits_keep_third_hit_payoffs_and_ignore_dodges(self):
        for name, counter in [('Guilty Longinus', 'guilty_upper'), ('Azure Drakonyx', 'rampage_stack')]:
            for reverse in (False, True):
                s, a, e = await session(name, 'Noctilune', level=1, reverse=reverse)
                s.avatar_bonuses[e] = replace(NULL_BONUSES, dodge_chance=1)
                for _ in range(3):
                    await round_trace(s, a, e, 'attack', 'charge', roll=0)
                self.assertEqual(s.ability.counters.get((a, counter), 0), 0)
                s.avatar_bonuses[e] = NULL_BONUSES
                traces = []
                for _ in range(3):
                    s.stamina_manager.stamina[a] = 20
                    traces.append(await round_trace(s, a, e, 'attack', 'charge'))
                self.assertEqual(s.ability.counters[a, counter], 0)
                if name == 'Guilty Longinus':
                    self.assertIn('BURST! 40 TRUE damage', traces[-1]['logs'])
                else:
                    self.assertIn('25%', traces[-1]['logs'])

    async def test_radiant_dodge_does_not_spend_rush_cooldown(self):
        for reverse in (False, True):
            s, a, e = await session('Radiant Valkyrie', level=1, reverse=reverse)
            s.avatar_bonuses[e] = replace(NULL_BONUSES, dodge_chance=1)
            for _ in range(4):
                await round_trace(s, a, e, 'attack', 'charge', roll=0)
                self.assertEqual(s.ability.cooldowns.get((a, 'radiant_rush'), 0), 0)
            s.avatar_bonuses[e] = NULL_BONUSES
            trace = await round_trace(s, a, e, 'attack', 'charge')
            self.assertGreater(trace['damage'][a], 0)
            self.assertEqual(s.ability.cooldowns[a, 'radiant_rush'], 1)

    async def test_lifesteal_uses_overkill_bounded_hp_damage_in_both_orders(self):
        for reverse in (False, True):
            s, a, e = await session('Cobalt Dragoon', level=1, reverse=reverse)
            s.hp[a] -= 100
            s.hp[e] = 5
            trace = await round_trace(s, a, e, 'attack', 'charge')
            self.assertEqual(trace['damage'][a], 5)
            self.assertEqual(trace['hp_after'][a] - trace['hp_before'][a], 1)
            self.assertIn('healed **1** HP', trace['logs'])

    async def test_once_hit_rule_is_consumed_only_by_a_landed_move(self):
        # A supported DSL contract fixture, exercised through full rounds.
        for reverse in (False, True):
            s, a, e = await session('Victory Valkyrie', level=1, reverse=reverse)
            s.blades[a]['name'] = 'Once hit contract fixture'
            s.blades[a]['abilities'] = [{'name': 'Once hit fixture', 'rules': [{
                'when': 'on_attack_hit', 'once': 'battle', 'do': [
                    {'op': 'buff', 'stat': 'attack', 'amount': 5, 'turns': 99}]}]}]
            s.ability._compiled.clear()
            s.status.add_shield(e, 10000)
            for _ in range(4):
                await round_trace(s, a, e, 'attack', 'charge')
            self.assertFalse(s.ability.once_fired)
            self.assertEqual(s.status.get_buff_bonus(a, 'attack'), 0)
            s.status.shield_hp[e] = 0
            for _ in range(2):
                s.stamina_manager.stamina[a] = 20
                await round_trace(s, a, e, 'attack', 'charge')
            self.assertEqual(s.status.get_buff_bonus(a, 'attack'), 5)
            self.assertEqual(len(s.ability.once_fired), 1)

    async def test_twin_damage_reflect_does_not_fire_on_avatar_dodge(self):
        for reverse in (False, True):
            s, a, e = await session('Victory Valkyrie', 'Twin Nemesis', level=1, reverse=reverse)
            s.avatar_bonuses[e] = replace(NULL_BONUSES, dodge_chance=1)
            trace = await round_trace(s, a, e, 'attack', 'charge', roll=0)
            self.assertEqual(trace['damage'][a], 0)
            self.assertEqual(trace['hp_after'][a], trace['hp_before'][a])
            self.assertNotIn('reflected', trace['logs'])

    async def test_both_reflect_windows_work_in_an_attack_mirror(self):
        for reverse in (False, True):
            s, a, e = await session('Janus Bahamut', 'Noctilune', level=1, reverse=reverse)
            s.ability.reflect_windows[a] = [50, 3]
            s.ability.reflect_windows[e] = [50, 3]
            trace = await round_trace(s, a, e, 'attack', 'attack')
            for source, target in ((a, e), (e, a)):
                expected = trace['damage'][target] + math.ceil(trace['damage'][source] * .5)
                self.assertEqual(trace['hp_before'][source] - trace['hp_after'][source], expected)
            self.assertEqual(trace['logs'].count('actual HP damage'), 2)

    async def test_unicorn_horn_charge_bank_and_special_priority_both_slots(self):
        for level in (1,50,100):
            results = []
            for reverse in (False,True):
                with self.subTest(level=level, reverse=reverse):
                    s,a,e = await session('Unlock Unicorn',level=level,reverse=reverse)
                    traces = []
                    for charge in (1,2):
                        r = await round_trace(s,a,e,'defense','attack')
                        self.assertEqual(s.ability.counters.get((a,'horn_charge')),charge)
                        self.assertNotIn('Unicorn Reversal — Counter',r['logs'])
                        traces.append(r['damage'][e])
                    self.assertEqual(*traces)
                    r = await round_trace(s,a,e,'special','attack')
                    self.assertEqual(s.ability.counters.get((a,'horn_charge')),0)
                    self.assertIn('Horn Release** — +',r['logs'])
                    self.assertIn('20% less damage',r['logs'])
                    self.assertNotIn('Unicorn Reversal — Counter',r['logs'])
                    self.assertEqual(s.ability.cooldowns.get((a,'alicorn_release_ready'),0),0)
                    self.assertNotIn(a,s.ability.resist_windows)
                    results.append((r['damage'][a],r['damage'][e]))
                    # No second charged payoff without earning it.
                    r = await round_trace(s,a,e,'special','charge')
                    self.assertNotIn('Horn Release** — +',r['logs'])
            self.assertEqual(*results)

    async def test_unicorn_counter_alternative_and_disabled_release(self):
        for reverse in (False,True):
            for move in ('charge','special'):
                s,a,e = await session('Unlock Unicorn',reverse=reverse)
                for _ in range(2):
                    await round_trace(s,a,e,'defense','attack')
                if move == 'special':
                    s.ability.ability_2_disabled[a] = True
                # The counter remains available when the charged Special
                # is not selected or its second ability is disabled.
                r = await round_trace(s,a,e,move,'attack')
                self.assertIn('damage reduced by 25%',r['logs'])
                self.assertIn('reflected',r['logs'])
                self.assertNotIn('Horn Release** — +',r['logs'])
                self.assertEqual(s.ability.counters.get((a,'horn_charge')),0)
            s,a,e = await session('Unlock Unicorn',reverse=reverse)
            await round_trace(s,a,e,'defense','stamina')
            self.assertEqual(s.ability.counters.get((a,'horn_charge'),0),0)
            s.status.silenced_turns[a] = 3
            await round_trace(s,a,e,'defense','attack')
            self.assertEqual(s.ability.counters.get((a,'horn_charge'),0),0)

    async def test_authored_special_evasion_full_rounds_both_slots(self):
        for name, pct, duration, roll, chance in (
            ('Thermal Pisces', .30, 2, .40, 50),
            ('Hazard Cognite', .20, 1, .27, 35),
        ):
            for level in (1, 50, 100):
                for reverse in (False, True):
                    with self.subTest(name=name, level=level, reverse=reverse):
                        s, a, e = await session(name, level=level, reverse=reverse)
                        # Original roll above the passive chance; casting itself
                        # must not favor whichever player acts first.
                        first = await round_trace(s,a,e,'special','attack',roll=roll)
                        self.assertGreater(first['damage'][e],0)
                        self.assertEqual(s._special_evasion[a][:3],(2,1+duration,pct))
                        for _ in range(duration):
                            trace = await round_trace(s,a,e,'charge','attack',roll=roll)
                            self.assertEqual(trace['damage'][e],0)
                            self.assertIn(f'{chance}% chance',trace['logs'])
                        expired = await round_trace(s,a,e,'charge','attack',roll=roll)
                        self.assertGreater(expired['damage'][e],0)
                        self.assertNotIn(a,s._special_evasion)

    async def test_authored_special_evasion_refresh_and_multihit(self):
        from cogs.battle import special_guard
        for reverse in (False,True):
            s,a,e = await session('Thermal Pisces', reverse=reverse)
            await round_trace(s,a,e,'special','attack',roll=.40)
            await round_trace(s,a,e,'special','attack',roll=.40)
            self.assertEqual(s._special_evasion[a][:3],(2,4,.30))
            s.status.add_shield(a,60)
            s.stamina_manager.gauge[e] = 150
            trace = await round_trace(s,a,e,'charge','special',roll=.40)
            self.assertEqual(trace['damage'][e],0)
            self.assertEqual(s.status.get_shield(a),60)
            self.assertIn('50% chance)  ×16',trace['logs'])
            # The chance is 50%, not guaranteed or stacked to 80%.
            trace = await round_trace(s,a,e,'charge','attack',roll=.60)
            self.assertGreater(trace['damage'][e],0)
            self.assertEqual(special_guard.evasion_bonus(s,e),(0.0,None))
            fresh,fa,fe = await session('Thermal Pisces')
            self.assertEqual(special_guard.evasion_bonus(fresh,fa),(0.0,None))
            blade = s.blades[a]
            for candidate in (
                {**blade,'custom':True}, {**blade,'story_unknown':True},
                {**blade,'boss_source':'copy'}, {**blade,'id':'custom_test'}
            ):
                special_guard.activate_evasion(fresh,fa,candidate,blade['special_move'],[])
                self.assertFalse(getattr(fresh,'_special_evasion',{}))

    async def test_dodge_does_not_award_damage_taken_gauge(self):
        for reverse in (False, True):
            for move in ('attack', 'special'):
                s, a, e = await session('Blood Dragon', level=1, reverse=reverse)
                s.avatar_bonuses[e] = replace(NULL_BONUSES, dodge_chance=1)
                trace = await round_trace(s, a, e, move, 'charge', roll=0)
                self.assertEqual(trace['damage'][a], 0)
                self.assertEqual(s.stamina_manager.gauge[e], 50)  # Charge only.


if __name__ == '__main__':
    unittest.main()
