"""Cho-Z mount and secret Turbo Wings HP barrier regressions."""
import asyncio
import copy
import math
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from tools.test_repeated_battle_audit import H, session, round_trace
from cogs.battle import turbo_wings as T
from cogs.battle.combat_rules import commit_hp_damage
from utils.spin_mode import resolve, modes
from cogs.battle.battle import _apply_parts
from utils.loadout import assemble_blade_stats

def mode(name, selected):
    return resolve({'spin_mode': {name:selected}}, copy.deepcopy(H.get_beyblade(name)))

class TurboWings(unittest.IsolatedAsyncioTestCase):
    def test_all_turbo_base_totals_are_553(self):
        from utils.bey_components import assemble, reconcile
        for name in ('Cho-Z Valkyrie','Cho-Z Achilles','Cho-Z Spriggan'):
            raw=H.get_beyblade(name)
            self.assertEqual(sum(raw['stats'].values()),553)
            for selected in [None,*modes(raw)]:
                profile={'inventory':[name], 'active_beyblade':name,
                         'parts':[], 'equipped_parts':[]}
                if selected:
                    profile['spin_mode']={name:selected}
                reconcile(profile)
                mounted=resolve(profile, raw)
                assembled,_=assemble(profile,mounted)
                self.assertEqual(assembled['stats'],mounted['stats'])
                self.assertEqual(sum(assembled['stats'].values()),553)

    async def test_mount_modes_use_real_type_and_stats(self):
        name='Cho-Z Spriggan'
        raw=H.get_beyblade(name)
        self.assertEqual(modes(raw),['Attack','Defense','Stamina'])
        self.assertEqual(sum(raw['stats'][x] for x in ('attack','defense','stamina')),363)
        for selected, primary in (('Attack','attack'),('Defense','defense'),('Stamina','stamina')):
            p=H.seed_profile(101, blade=name, inventory=[name], spin_mode={name:selected})
            mounted = _apply_parts(raw,p)
            self.assertEqual(mounted['type'],selected)
            self.assertEqual(mounted['active_spin_mode'],selected)
            self.assertEqual(mounted['stats'][primary],145)
            stats, _, _, _, _ = assemble_blade_stats(p,raw,include_parts=False)
            self.assertEqual(stats['stats'][primary],145)
            s,a,e=await session(mounted)
            self.assertEqual(s.blades[a]['type'],selected)
            self.assertEqual(s.type_gimmicks.types[a],selected.lower())
            self.assertTrue(T.active(s,a))
            self.assertIn('TURBO WINGS AWAKENED', '\n'.join(s._setup_log))

    def test_deck_preview_uses_the_same_mount(self):
        from cogs.ui.deck_ui import _format_slot_field
        from utils.bey_components import reconcile
        from utils.bey_deck import get_deck_slots
        name = 'Cho-Z Spriggan'
        for selected, values in (('Attack',(145,116,102)),('Defense',(102,145,116)),('Stamina',(102,116,145))):
            profile = {'inventory':[name], 'active_beyblade':name,
                       'parts':[], 'equipped_parts':[], 'spin_mode':{name:selected}}
            reconcile(profile)
            _, text = _format_slot_field(profile, 0, get_deck_slots(profile)[0])
            self.assertIn(selected, text)
            self.assertIn(f'⚔️ `{values[0]}` · 🛡️ `{values[1]}` · 🌀 `{values[2]}`', text)

    async def test_real_rounds_mismatch_match_then_burst(self):
        blades=['Cho-Z Valkyrie',mode('Cho-Z Achilles','Attack'),mode('Cho-Z Achilles','Defense')]
        blades += [mode('Cho-Z Spriggan',m) for m in ('Attack','Defense','Stamina')]
        for blade in blades:
            for level in (1,100):
                for reverse in (False,True):
                    s,a,e=await session(blade,level=level,reverse=reverse)
                    floor=T.floor(s,a)
                    self.assertEqual(floor,math.ceil(s.max_hp_per_player[a]/2))
                    self.assertTrue(T.active(s,a))
                    self.assertIn('TURBO WINGS AWAKENED', '\n'.join(s._setup_log))
                    # Start just above the threshold; the incoming real Attack
                    # or Special attempts to cross it.
                    s.hp[a]=floor+1
                    with patch.object(T,'choose',new=AsyncMock(side_effect=[(1,2),(2,2)])) as choice:
                        x=await round_trace(s,a,e,'charge','attack')
                        self.assertEqual(s.hp[a],floor)
                        self.assertTrue(T.active(s,a))
                        self.assertEqual(x['damage'][e],1)
                        self.assertEqual(choice.await_count,1)
                        # Many hits cannot re-prompt in one exchange.
                        s.stamina_manager.gauge[e]=150
                        await round_trace(s,a,e,'charge','special')
                        self.assertEqual(s.hp[a],floor)
                        self.assertFalse(T.active(s,a))
                        self.assertEqual(choice.await_count,2)
                        x=await round_trace(s,a,e,'charge','attack')
                        self.assertLess(s.hp[a],floor)
                        self.assertEqual(choice.await_count,2)
                    fresh,b,_=await session(blade,level=level,reverse=reverse)
                    self.assertTrue(T.active(fresh,b))

    async def test_true_damage_dots_and_exact_threshold(self):
        s,a,e=await session('Cho-Z Valkyrie')
        floor=T.floor(s,a)
        self.assertEqual(commit_hp_damage(s,a,s.hp[a]-floor),s.max_hp_per_player[a]-floor)
        self.assertEqual(s.hp[a],floor)
        self.assertIn(a,s._turbo_pending)
        self.assertEqual(s.ability.dranzer.terminal(a,999999,[]),0)
        self.assertEqual(s.hp[a],floor)
        # True Judgement spells use the same floor.
        from cogs.battle.unknown_org import judgement_damage
        self.assertEqual(judgement_damage(s,a,False),0)
        self.assertEqual(s.hp[a],floor)
        self.assertEqual(s._turbo_pending,{a})
        with patch.object(T,'choose',new=AsyncMock(return_value=(2,1))) as c:
            await T.resolve_pending(s,[])
            self.assertEqual(c.await_count,1)
        self.assertEqual(s._turbo_pending,set())
        self.assertTrue(T.active(s,a))
        ctrl,b,f=await session('Victory Valkyrie')
        self.assertFalse(T.active(ctrl,b))
        self.assertEqual(commit_hp_damage(ctrl,b,999999),ctrl.max_hp_per_player[b])
        self.assertEqual(ctrl.hp[b],0)

    async def test_other_finish_conditions_win_over_wings(self):
        for finish in ('ringout','survival'):
            s,a,e=await session('Cho-Z Achilles')
            s.hp[a]=T.floor(s,a)+1
            if finish=='ringout':
                s.stability_manager.stability[a]=1
            else:
                s.stamina_manager.stamina[a]=0
            with patch.object(T,'choose',new=AsyncMock(return_value=(1,2))) as ask:
                await round_trace(s,a,e,'charge','attack')
                self.assertEqual(s.hp[a],0)
                self.assertEqual(s.finish_for(a),finish)
                ask.assert_not_awaited()

    async def test_secret_buttons_and_npc(self):
        view=T.WingChoice(('101','102'))
        def interaction(user_id):
            return SimpleNamespace(user=SimpleNamespace(id=user_id),
                                   response=SimpleNamespace(send_message=AsyncMock()))
        first=interaction(101)
        await view.children[0].callback(first)
        first.response.send_message.assert_awaited_once_with(
            'Your secret choice (1) is locked.',ephemeral=True)
        await view.children[1].callback(interaction(101))
        await view.children[1].callback(interaction(999))
        self.assertEqual(view.answers,{'101':1})
        self.assertFalse(view.complete)
        await view.children[1].callback(interaction(102))
        self.assertEqual(view.answers,{'101':1,'102':2})
        self.assertTrue(view.complete)
        self.assertTrue(view.is_finished())
        s,a,e=await session('Cho-Z Valkyrie')
        s.npc_controller=SimpleNamespace(key=e)
        async def send(*args,**kwargs):
            npcview=kwargs['view']
            self.assertEqual(npcview.answers,{e:2})
            await npcview.children[0].callback(interaction(int(a)))
            return SimpleNamespace(edit=AsyncMock())
        with patch.object(s.channel,'send',side_effect=send),patch.object(T.random,'randint',return_value=2):
            self.assertEqual(await T.choose(s,a,e),(1,2))

    async def test_timeout_auto_picks_and_forfeit_cancels_prompt(self):
        s,a,e=await session('Cho-Z Valkyrie')
        with patch.object(T.WingChoice,'wait',new=AsyncMock(return_value=True)), \
                patch.object(T.random,'randint',side_effect=[1,2]):
            self.assertEqual(await T.choose(s,a,e),(1,2))
        opened=asyncio.Event()
        async def send(*args,**kwargs):
            opened.set()
            return SimpleNamespace(edit=AsyncMock())
        with patch.object(s.channel,'send',side_effect=send):
            task=asyncio.create_task(T.choose(s,a,e))
            await opened.wait()
            s.finished=True
            s._done_event.set()
            self.assertIsNone(await asyncio.wait_for(task,timeout=1))

    async def test_mirror_choices_are_independent(self):
        s,a,e=await session('Cho-Z Valkyrie','Cho-Z Achilles')
        for key in (a,e):
            commit_hp_damage(s,key,999999)
        with patch.object(T,'choose',new=AsyncMock(side_effect=[(1,1),(1,2)])):
            await T.resolve_pending(s,[])
        self.assertFalse(T.active(s,a))
        self.assertTrue(T.active(s,e))
        self.assertEqual(s.hp[a],math.ceil(s.max_hp_per_player[a]/2))
        self.assertEqual(s.hp[e],math.ceil(s.max_hp_per_player[e]/2))
