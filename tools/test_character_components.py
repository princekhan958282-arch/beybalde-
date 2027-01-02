"""Isolated migration/equipment/battle regression tests; no Discord login.
Run: python -m unittest tools.test_character_components
"""
from __future__ import annotations
import asyncio
import copy
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from utils.character_registry import ROOT, REGISTRY, CharacterRegistry, CORE_STATS, load_beys, load_avatars
from utils.bey_components import EquipmentError, assemble, compatible, equip, reconcile, select_instance
from utils import database as DB
from utils.userstore import UserStore
from utils.loadout import effective_blade
from cogs.economy.shop import PARTS_CATALOG, PurchaseError, apply_part_purchase, get_part_stat_deltas

BASELINE = json.loads((ROOT / 'docs/component_migration_baseline.json').read_text(encoding="utf-8"))

BEY_CORRECTIONS = json.loads((ROOT / 'docs/bey_skill_regression_baseline.json').read_text(encoding="utf-8"))['beys']
HP_CORRECTIONS = json.loads((ROOT / 'docs/hp_balance_regression_baseline.json').read_text(encoding="utf-8"))['beys']
DEFENSE_CORRECTIONS = json.loads((ROOT / 'docs/defense_balance_regression_baseline.json').read_text(encoding="utf-8"))['beys']
SKILL_CORRECTIONS = json.loads((ROOT / 'docs/avatar_skill_regression_baseline.json').read_text(encoding="utf-8"))['avatars']
AVATAR_HP_CORRECTIONS = json.loads((ROOT / 'docs/avatar_hp_regression_baseline.json').read_text(encoding="utf-8"))['avatars']
BLADER_AUDIT_CORRECTIONS = json.loads((ROOT / 'docs/blader_skill_audit_baseline.json').read_text(encoding="utf-8"))['avatars']
DRANZER_ADDITIONS = {f'BB{132+i}': name for i, name in enumerate(
    ('Dranzer G', 'Black Dranzer', 'Dranzer F', 'Dranzer V', 'Dranzer V2', 'Dranzer GT', 'Dranzer MS'))}
OCTOBER_ADDITIONS = {f'BB{139+i}': name for i, name in enumerate(
    ('Golden Imperial Dragon', 'Black Valkyrie', 'Black Brave Valkyrie',
     'Ultimate Dark Valkyrie', 'Strike Longinus', 'Dragon Circle',
     'Legend Spriggan', 'Shelter Regulus', 'Abyss Fang', 'Deathscyth Longinus'))}
OCTOBER_ADDITIONS.update({'BB149': 'S,Dragon Killer', 'BB150': 'Black Legend'})
BURST_ADDITIONS = {f'BB{151+i}': name for i, name in enumerate(
    ('Silver Valkyrie', 'Arc Bahamut', 'Circle Bahamut', 'Judgement Joker',
     'Jail Jormungand', 'Greatest Raphael', 'Bushin Ashura', 'Orb Engaard', 'Ace Dragon'))}

FOUR_BURST_ADDITIONS = {f'BB{160+i}': name for i, name in enumerate(
    ('Black Especially', 'Grand Dragon', 'Heaven Pegasus', 'Hyperion Burn Cho Xceed'))}
BOSS_ORIGINAL_ADDITIONS = {f'BB{165+i}': name for i, name in enumerate(
    ('Aetherion Drakos org', 'ARGUS PRIME org', 'LIONHEART SOVEREIGN org', 'NEMESIS ÆTHERION org'))}

BIT_BEAST_AVATAR_ADDITIONS = {
    'avatar_bb_wonder_valkyrie': 'Wonder Valkyrie',
    'avatar_bb_dragoon': 'Dragoon',
    'avatar_bb_driger': 'Driger',
    'avatar_bb_dranzer': 'Dranzer',
    'avatar_bb_omega_whisper': 'Omega Whisper',
    'avatar_bb_wolborg': 'Wolborg',
    'avatar_bb_azeroth': 'Azeroth',
    'avatar_veyrath': 'Veyrath',
    'avatar_og_tala': 'Tala',
}

BURST_BLADER_ADDITIONS = {'avatar_s109': 'Lui Shirosagi', 'avatar_s110': 'Xander Shakadera', 'avatar_s111': 'Zac Kaneguro', 'avatar_s112': 'Yugo Nansui', 'avatar_s113': 'Ukyo Ibuki', 'avatar_s114': 'Quon Limon', 'avatar_s115': 'Gabe Brunai', 'avatar_s116': 'Naoki Minamo', 'avatar_s117': 'Ben Azuki', 'avatar_s118': 'Jin Aizawa', 'avatar_s201': 'Free De La Hoya', 'avatar_s202': 'Silas Karlisle', 'avatar_s203': 'Cuza Ackermann', 'avatar_s204': 'Boa Alcazaba', 'avatar_s205': 'Joshua Burns', 'avatar_s206': 'Ghasem Madal', 'avatar_s207': 'Kurt Baratier', 'avatar_s208': 'Norman Tarver', 'avatar_s209': 'Ren Wu Sun', 'avatar_s210': 'Clio Delon', 'avatar_s211': 'Kit Lopez', 'avatar_s212': 'Shasa Guten', 'avatar_s213': 'Stan Hamburg', 'avatar_s214': 'Rickson Clay', 'avatar_s215': 'Ivan Zakovic', 'avatar_s216': 'Red Eye', 'avatar_s217': 'Shu Kurenai (Evolution)', 'avatar_s301': 'Aiger Akabane', 'avatar_s302': 'Ranjiro Kiyama', 'avatar_s303': 'Fubuki Sumiye', 'avatar_s304': 'Phi', 'avatar_s305': 'Suoh Genji', 'avatar_s306': 'Hae-jin Oh', 'avatar_s307': 'Laban Vanot', 'avatar_s308': 'Xavier Bogard', 'avatar_s309': 'Kyle Hakim', 'avatar_s310': 'Evel Oxford', 'avatar_s311': 'Hyde', 'avatar_s312': 'Count Nightfell', 'avatar_s314': 'Toko Aoi', 'avatar_s317': 'Valt Aoi (Turbo)', 'avatar_s318': 'Shu Kurenai (Turbo)', 'avatar_s319': 'Lui Shirosagi (Turbo)', 'avatar_s320': 'Free De La Hoya (Turbo)', 'avatar_s321': 'Phi (Upgraded)'}

def digest(document):
    return hashlib.sha256(json.dumps(document, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()).hexdigest()

def profile():
    return {'user_id': '701', 'inventory': ['Dranzer', 'Dranzer'], 'active_beyblade': 'Dranzer',
            'coins': 10000, 'parts': ['Destroy Driver', 'Atomic Driver', 'Over Disk', 'Nexus Disk'],
            'equipped_parts': [], 'bey_progress': {}, 'xp': 0}

class MigrationTests(unittest.TestCase):
    def test_every_record_and_every_original_field_is_preserved(self):
        for kind, entries in (('bey', load_beys().values()), ('avatar', load_avatars()['avatars'])):
            baseline = BASELINE['beys' if kind == 'bey' else 'avatars']
            additions = {**DRANZER_ADDITIONS, **OCTOBER_ADDITIONS, **BURST_ADDITIONS, **FOUR_BURST_ADDITIONS, **BOSS_ORIGINAL_ADDITIONS, 'BB164': 'Blast Jinnius', 'BB_MALPHAS': 'Crimson Malice Malphas', 'BB169': 'Galactic Astral', 'BB170': 'Prime Whisper', 'BB171': 'Eclipse Thunderbird', 'BB172': 'Cerberus', 'BB173': 'Diablo Fusion', 'wolborg_silver': 'Wolborg (ウルボーグ)', 'BB174': 'Soar Phoenix', 'BB175': 'Beat Tyranno'} if kind == 'bey' else {**BIT_BEAST_AVATAR_ADDITIONS, **BURST_BLADER_ADDITIONS}
            self.assertEqual({v['id'] for v in entries}, set(baseline) | set(additions))
            for value in entries:
                if value['id'] in additions:
                    self.assertEqual(value['name'], additions[value['id']])
                    continue  # New kits have dedicated behavioral/stock-data coverage in test_dranzer.
                expected = baseline[value['id']]
                # Includes complete abilities, transformations, skills, images,
                # shop metadata, cooldowns and every other original field.
                with self.subTest(kind=kind, id=value['id'], name=value['name']):
                    correction = (SKILL_CORRECTIONS if kind == 'avatar' else BEY_CORRECTIONS).get(value['id'])
                    expected_hash = expected['sha256']
                    if correction:
                        self.assertEqual(correction['migration_sha256'], expected_hash)
                        self.assertEqual(correction['name'], value['name'])
                        expected_hash = correction['sha256']
                    hp_correction = HP_CORRECTIONS.get(value['id']) if kind == 'bey' else None
                    if hp_correction:
                        self.assertEqual(hp_correction['previous_sha256'], expected_hash)
                        expected_hash = hp_correction['sha256']
                    defense_correction = DEFENSE_CORRECTIONS.get(value['id']) if kind == 'bey' else None
                    if defense_correction:
                        self.assertEqual(defense_correction['previous_sha256'], expected_hash)
                        self.assertEqual(defense_correction['name'], value['name'])
                        expected_hash = defense_correction['sha256']
                    avatar_hp_correction = AVATAR_HP_CORRECTIONS.get(value['id']) if kind == 'avatar' else None
                    if avatar_hp_correction:
                        self.assertEqual(avatar_hp_correction['previous_sha256'], expected_hash)
                        expected_hash = avatar_hp_correction['sha256']
                    blader_correction = BLADER_AUDIT_CORRECTIONS.get(value['id']) if kind == 'avatar' else None
                    if blader_correction:
                        self.assertEqual(blader_correction['previous_sha256'], expected_hash)
                        self.assertEqual(blader_correction['name'], value['name'])
                        expected_hash = blader_correction['sha256']
                    self.assertEqual(digest({field: value[field] for field in expected['fields']}), expected_hash)
        for folder, number in (('beys', 178), ('avatars', 108), ('parts/disks', 196), ('parts/drivers', 195)):
            self.assertEqual(len(list((ROOT / folder).glob('*.json'))), number)
        for folder in ('beys', 'avatars'):
            self.assertFalse(any(p.is_dir() for p in (ROOT / folder).iterdir()))
        self.assertFalse((ROOT / 'data/beyblades.json').exists())
        self.assertFalse((ROOT / 'cogs/avatar/avatar_data.json').exists())

    def test_skill_corrections_reference_existing_avatar_records(self):
        self.assertTrue(SKILL_CORRECTIONS)
        self.assertLessEqual(set(SKILL_CORRECTIONS), set(BASELINE['avatars']))

    def test_avatar_hp_corrections_reference_existing_avatar_records(self):
        self.assertTrue(AVATAR_HP_CORRECTIONS)
        self.assertEqual(set(AVATAR_HP_CORRECTIONS), set(BASELINE['avatars']))

    def test_parts_preserve_verified_prices_and_tradeoffs(self):
        catalog = {p['name']: p for p in PARTS_CATALOG}
        for old in BASELINE['parts']:
            new = catalog[old['name']]
            self.assertEqual({k: new[k] for k in old}, old)
            if old['type'] != 'ring':
                expected = dict.fromkeys(CORE_STATS, 0)
                expected[old['stat']] += old['bonus']
                if old.get('penalty_stat'):
                    expected[old['penalty_stat']] -= old.get('penalty', 0)
                for stat, value in old.get('penalties', {}).items():
                    expected[stat] -= value
                self.assertEqual(new['stats'], expected)
                self.assertEqual(get_part_stat_deltas([new['name']]), {s: n for s, n in expected.items() if n})

    def test_defaults_preserve_every_legacy_statline(self):
        for blade in load_beys().values():
            assembled, delta = assemble({}, blade)
            self.assertEqual(assembled['stats'], blade['stats'])
            self.assertEqual(delta, dict.fromkeys(CORE_STATS, 0))

    def test_ids_names_aliases_and_private_copies(self):
        blade = DB.get_beyblade('Dranzer')
        self.assertEqual(DB.get_beyblade(blade['id'])['name'], 'Dranzer')
        self.assertEqual(DB.get_beyblade('dRaNzEr')['id'], blade['id'])
        blade['stats']['attack'] = -999
        self.assertNotEqual(DB.get_beyblade('Dranzer')['stats']['attack'], -999)

    def test_bad_reload_is_rejected_without_overriding_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'avatars').mkdir()
            source = copy.deepcopy(load_avatars()['avatars'][0])
            (root / 'avatars/a.json').write_text(json.dumps(source))
            registry = CharacterRegistry(root)
            before = copy.deepcopy(registry.load('avatar'))
            (root / 'avatars/b.json').write_text(json.dumps(source))
            with self.assertRaisesRegex(ValueError, 'duplicate'):
                registry.load('avatar', reload=True)
            self.assertEqual(registry.load('avatar'), before)
            (root / 'avatars/b.json').write_text('{ malformed')
            with self.assertRaisesRegex(ValueError, 'b.json'):
                registry.load('avatar', reload=True)

    def test_missing_core_stat_and_nested_character_files_fail(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'parts/drivers').mkdir(parents=True)
            part = copy.deepcopy(REGISTRY.part('Destroy Driver'))
            del part['stats']['hp']
            (root / 'parts/drivers/bad.json').write_text(json.dumps(part))
            with self.assertRaisesRegex(ValueError, 'hp'):
                CharacterRegistry(root).load('driver')
            (root / 'avatars/type').mkdir(parents=True)
            (root / 'avatars/a.json').write_text(json.dumps(load_avatars()['avatars'][0]))
            (root / 'avatars/type/b.json').write_text('{}')
            with self.assertRaisesRegex(ValueError, 'subfolders'):
                CharacterRegistry(root).load('avatar')

class EquipmentTests(unittest.TestCase):
    def setUp(self):
        self.profile = profile()
        reconcile(self.profile)
        self.blade = DB.get_beyblade('Dranzer')

    def test_replacement_and_repeated_equip_do_not_stack(self):
        equip(self.profile, 'Destroy Driver')
        equip(self.profile, 'Nexus Disk')
        first, _ = assemble(self.profile, self.blade)
        for _ in range(5):
            equip(self.profile, 'Nexus Disk')
            equip(self.profile, 'Destroy Driver')
        self.assertEqual(assemble(self.profile, self.blade)[0]['stats'], first['stats'])
        equip(self.profile, 'Atomic Driver')
        changed, delta = assemble(self.profile, self.blade)
        self.assertEqual(changed['stats'], dict(self.blade['stats'], **{s: self.blade['main_frame'][s] + REGISTRY.part('Nexus Disk')['stats'][s] + REGISTRY.part('Atomic Driver')['stats'][s] for s in CORE_STATS}))
        self.assertEqual(changed['stats']['attack'], self.blade['main_frame']['attack'] + 10)
        equip(self.profile, 'Over Disk')
        _, delta = assemble(self.profile, self.blade)
        self.assertEqual(delta, {s: REGISTRY.part('Over Disk')['stats'][s] + REGISTRY.part('Atomic Driver')['stats'][s] - sum(REGISTRY.part(self.blade['default_parts'][slot])['stats'][s] for slot in ('disk','driver')) for s in CORE_STATS})
        self.assertEqual(self.blade, DB.get_beyblade('Dranzer'))

    def test_every_component_contributes_independently(self):
        # Synthetic fixture verifies HP as well: shipped parts currently have
        # no HP bonuses. This fixture never changes production balance data.
        custom_disk = copy.deepcopy(REGISTRY.part('Over Disk'))
        custom_disk['stats'] = {'hp': 3, 'attack': 5, 'defense': 7, 'stamina': 11}
        custom_driver = copy.deepcopy(REGISTRY.part('Destroy Driver'))
        custom_driver['stats'] = {'hp': 2, 'attack': -2, 'defense': 1, 'stamina': -1}
        original = REGISTRY.part
        def lookup(value):
            for p in (custom_disk, custom_driver):
                if value in (p['id'], p['name']): return p
            return original(value)
        with patch.object(REGISTRY, 'part', side_effect=lookup):
            equip(self.profile, 'Over Disk')
            equip(self.profile, 'Destroy Driver')
            assembled, delta = assemble(self.profile, self.blade)
        for stat in CORE_STATS:
            self.assertEqual(assembled['stats'][stat], self.blade['main_frame'][stat] + custom_disk['stats'][stat] + custom_driver['stats'][stat])

    def test_two_copies_have_distinct_builds_and_exclusive_parts(self):
        equip(self.profile, 'Destroy Driver')
        first, second = self.profile['bey_instances']
        select_instance(self.profile, second['instance_id'])
        previous = second['parts']['driver']
        result = equip(self.profile, 'Destroy Driver')
        self.assertEqual(result['swapped_instance_id'], first['instance_id'])
        self.assertEqual(first['parts']['driver'], previous)
        equip(self.profile, 'Atomic Driver')
        self.assertNotEqual(first['parts'], second['parts'])
        select_instance(self.profile, first['instance_id'])
        equip(self.profile, 'Destroy Driver')
        self.assertIn('Destroy Driver', self.profile['equipped_parts'])
        self.assertEqual(assemble(self.profile, self.blade)[1]['attack'], 10 - REGISTRY.part(self.blade['default_parts']['driver'])['stats']['attack'])
        select_instance(self.profile, second['instance_id'])
        self.assertEqual(assemble(self.profile, self.blade)[1]['defense'], 12 - REGISTRY.part(self.blade['default_parts']['driver'])['stats']['defense'])

    def test_unowned_incompatible_and_removed_copy_rejected(self):
        with self.assertRaisesRegex(EquipmentError, 'not own'):
            equip(self.profile, 'Hyper Driver')
        part = REGISTRY.part('Destroy Driver')
        with patch.dict(part['compatibility'], {'types': ['Stamina']}):
            with self.assertRaisesRegex(EquipmentError, 'incompatible'):
                equip(self.profile, 'Destroy Driver')
        with self.assertRaises(EquipmentError):
            select_instance(self.profile, 'missing')

    def test_legacy_loadout_migrates_once_and_selling_releases_part(self):
        p = profile()
        p['parts'].append('Slash Ring')
        p['equipped_parts'] = ['Slash Ring', 'Destroy Driver', 'Nexus Disk']
        reconcile(p)
        snapshot = copy.deepcopy(p)
        reconcile(p)
        self.assertEqual(p, snapshot)
        from utils.bey_components import definition_for
        self.assertEqual({slot: definition_for(p, ident)['id'] for slot, ident in p['bey_instances'][0]['parts'].items()}, {'driver': 'destroy_driver', 'disk': 'nexus_disk'})
        self.assertEqual(set(p['bey_instances'][1]['parts']), {'disk','driver'})
        assembled, _ = assemble(p, self.blade)
        self.assertEqual(assembled['stats']['attack'], self.blade['main_frame']['attack'] + 29)
        p['parts'].remove('Destroy Driver')
        reconcile(p)
        self.assertEqual(definition_for(p, p['bey_instances'][0]['parts']['driver'])['id'], self.blade['default_parts']['driver'])

    def test_copy_removal_releases_equipment_and_preserves_remaining_id(self):
        equip(self.profile, 'Destroy Driver')
        remaining_id = self.profile['bey_instances'][1]['instance_id']
        self.profile['inventory'].remove('Dranzer')
        reconcile(self.profile)
        self.assertEqual(self.profile['bey_instances'][0]['instance_id'], remaining_id)
        self.assertEqual(set(self.profile['bey_instances'][0]['parts']), {'disk','driver'})
        self.assertIn('Destroy Driver', self.profile['parts'])

class PersistenceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.store = UserStore(str(root / 'users.db'), str(root / 'users.json'))
        self.patch = patch.object(DB, 'USER_STORE', self.store)
        self.patch.start()
        await DB.update_user(701, profile())
    async def asyncTearDown(self):
        self.patch.stop()
        if hasattr(self, "store") and hasattr(self.store, "close"):
            try:
                self.store.close()
            except Exception:
                pass
        try:
            self.temp.cleanup()
        except Exception:
            pass

    async def test_restart_keeps_builds_and_all_existing_progress(self):
        await DB.mutate_user(701, lambda p: equip(p, 'Destroy Driver'))
        before = await DB.get_user(701)
        restarted = UserStore(self.store.db_path, str(Path(self.temp.name) / "users.json"))
        try:
            with patch.object(DB, 'USER_STORE', restarted):
                self.assertEqual(await DB.get_user(701), before)
        finally:
            restarted.close()

    async def test_atomic_purchase_grants_part_and_charges_once(self):
        part = REGISTRY.part('Hyper Driver')
        results = await asyncio.gather(*(DB.mutate_user(701, lambda p: apply_part_purchase(p, part['name'])) for _ in range(2)), return_exceptions=True)
        self.assertEqual(sum(isinstance(r, PurchaseError) for r in results), 1)
        p = await DB.get_user(701)
        self.assertEqual(p['coins'], 10000 - part['price'])
        self.assertEqual(p['parts'].count(part['name']), 1)
        original = copy.deepcopy(p)
        with self.assertRaises(EquipmentError):
            await DB.mutate_user(701, lambda p: equip(p, 'Omega Driver'))
        self.assertEqual(await DB.get_user(701), original)

    async def test_shared_loadout_uses_selected_build_and_remains_a_snapshot(self):
        await DB.mutate_user(701, lambda p: equip(p, 'Destroy Driver'))
        blade = DB.get_beyblade('Dranzer')
        p = await DB.get_user(701)
        first, _, _ = await effective_blade(701, profile=p, blade=blade, include_avatar=False)
        self.assertEqual(first['stats']['attack'], blade['stats']['attack'] + 10 - REGISTRY.part(blade['default_parts']['driver'])['stats']['attack'])
        await DB.mutate_user(701, lambda p: equip(p, 'Atomic Driver'))
        second, _, _ = await effective_blade(701, blade=blade, include_avatar=False)
        self.assertEqual(first['stats']['attack'], blade['stats']['attack'] + 10 - REGISTRY.part(blade['default_parts']['driver'])['stats']['attack'])
        self.assertEqual(second['stats']['attack'], blade['stats']['attack'] - REGISTRY.part(blade['default_parts']['driver'])['stats']['attack'])
        self.assertNotEqual(first['component_snapshot']['parts'], second['component_snapshot']['parts'])

    async def test_custom_bey_keeps_legacy_equipment_and_authored_roster_untouched(self):
        custom = {'id': 'custom_701', 'name': 'Custom Test', 'stats': {'hp': 100, 'attack': 100, 'defense': 100, 'stamina': 100, 'special': 100}, 'abilities': []}
        p = profile()
        p.update(active_beyblade=custom['name'], active_custom_bey=True, custom_bey=custom, equipped_parts=['Destroy Driver'])
        before = copy.deepcopy(custom)
        effective, _, _ = await effective_blade(701, profile=p, blade=custom, include_avatar=False)
        self.assertEqual(effective['stats']['attack'], 110)
        self.assertEqual(custom, before)
        self.assertIsNone(REGISTRY.find_bey(custom['name']))

if __name__ == '__main__':
    unittest.main()
