"""
tests/test_blader_bit_beast_skills.py
--------------------------------------
Comprehensive test suite verifying the new Blader and Bit Beast Battle Skill system:
1. Blader energy initialization (100) and Bit Beast energy initialization (0).
2. Bit Beast turn-by-turn automatic charging (+15/turn up to 100 max cap).
3. Idempotent once-per-turn charging (no duplicate charging on re-renders).
4. Blader skill validation, immediate deduction, and unaffordable prevention.
5. Bit Beast skill validation, immediate deduction, and unaffordable prevention.
6. Prevention of negative energy and prevention of duplicate activations in the same round.
7. Independent activation of both Blader and Bit Beast skills in the same round.
8. UI Picker views disabling unaffordable buttons.
9. Energy reset when starting a new battle session.
10. End-to-end combat integration and battle log emission in BattleSession.
"""

import asyncio
import copy
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from cogs.battle.battle_skills import (
    BattleSkillManager,
    PlayerSkillState,
    BLADER_START_ENERGY,
    BIT_BEAST_START_ENERGY,
    BIT_BEAST_CHARGE_PER_TURN,
    MAX_ENERGY,
    STANDARD_SKILL_COSTS,
    DEFAULT_BIT_BEAST_SKILLS,
    DEFAULT_BLADER_SKILLS,
)
from cogs.battle.skill_views import BladerSkillPicker, BitBeastSkillPicker
from tools.sim_battle_ticks import build_pvp_session, play_round, FakeChannel, FakePlayer, get_beyblade


class TestPlayerSkillState(unittest.TestCase):
    def test_default_initialization(self):
        st = PlayerSkillState()
        self.assertEqual(st.blader_energy, 100)
        self.assertEqual(st.bit_beast_energy, 0)
        self.assertEqual(st.last_charged_turn, 0)
        self.assertIsNone(st.blader_pending)
        self.assertIsNone(st.bit_beast_pending)
        self.assertFalse(st.blader_energy_deducted)

    def test_backward_compatible_properties(self):
        st = PlayerSkillState(energy=80, pending=2)
        self.assertEqual(st.energy, 80)
        self.assertEqual(st.blader_energy, 80)
        self.assertEqual(st.pending, 2)
        self.assertEqual(st.blader_pending, 2)

        st.energy = 55
        self.assertEqual(st.energy, 55)
        self.assertEqual(st.blader_energy, 55)

        st.energy = 150  # Cap check
        self.assertEqual(st.blader_energy, 100)

        st.energy = -10  # Min check
        self.assertEqual(st.blader_energy, 0)


class TestBitBeastCharging(unittest.TestCase):
    def setUp(self):
        self.session = SimpleNamespace(
            round=1,
            players=[SimpleNamespace(id=101), SimpleNamespace(id=102)],
            blades={"101": {"type": "Attack", "name": "Dragoon"}, "102": {"type": "Defense", "name": "Draciel"}},
            avatar_cards={},
            hp={"101": 100, "102": 100},
            max_hp_per_player={"101": 100, "102": 100},
            max_hp=100,
            finished=False,
            moves={},
        )
        self.sm = BattleSkillManager(self.session)

    def test_turn_by_turn_charging(self):
        # Initial turn 0: energy is 0
        self.assertEqual(self.sm.get_bit_beast_energy("101"), 0)
        self.assertEqual(self.sm.get_bit_beast_energy("102"), 0)

        # Turn 1 -> 15
        self.sm.on_turn_start(1)
        self.assertEqual(self.sm.get_bit_beast_energy("101"), 15)
        self.assertEqual(self.sm.get_bit_beast_energy("102"), 15)

        # Turn 2 -> 30
        self.sm.on_turn_start(2)
        self.assertEqual(self.sm.get_bit_beast_energy("101"), 30)

        # Turn 3 -> 45
        self.sm.on_turn_start(3)
        self.assertEqual(self.sm.get_bit_beast_energy("101"), 45)

        # Turn 4 -> 60
        self.sm.on_turn_start(4)
        self.assertEqual(self.sm.get_bit_beast_energy("101"), 60)

        # Turn 5 -> 75
        self.sm.on_turn_start(5)
        self.assertEqual(self.sm.get_bit_beast_energy("101"), 75)

        # Turn 6 -> 90
        self.sm.on_turn_start(6)
        self.assertEqual(self.sm.get_bit_beast_energy("101"), 90)

        # Turn 7 -> 100 (capped at 100, not 105)
        self.sm.on_turn_start(7)
        self.assertEqual(self.sm.get_bit_beast_energy("101"), 100)

        # Turn 8+ -> remains 100
        self.sm.on_turn_start(8)
        self.assertEqual(self.sm.get_bit_beast_energy("101"), 100)

    def test_idempotent_charging_strictly_once_per_turn(self):
        # Calling on_turn_start multiple times in the same turn must only charge +15 once
        self.sm.on_turn_start(1)
        self.assertEqual(self.sm.get_bit_beast_energy("101"), 15)

        self.sm.on_turn_start(1)
        self.assertEqual(self.sm.get_bit_beast_energy("101"), 15)

        self.sm.on_turn_start(1)
        self.assertEqual(self.sm.get_bit_beast_energy("101"), 15)

        # Moving to Turn 2 charges once
        self.sm.on_turn_start(2)
        self.assertEqual(self.sm.get_bit_beast_energy("101"), 30)
        self.sm.on_turn_start(2)
        self.assertEqual(self.sm.get_bit_beast_energy("101"), 30)


class TestBladerSkillValidationAndDeduction(unittest.TestCase):
    def setUp(self):
        self.session = SimpleNamespace(
            round=1,
            players=[SimpleNamespace(id=101), SimpleNamespace(id=102)],
            blades={"101": {"type": "Attack"}, "102": {"type": "Defense"}},
            avatar_cards={"101": {"name": "Tyson", "character": "tyson", "skills": [
                {"name": "Skill 1", "energy_cost": 25},
                {"name": "Skill 2", "energy_cost": 50},
                {"name": "Skill 3", "energy_cost": 75},
            ]}},
            hp={"101": 100, "102": 100},
            max_hp_per_player={"101": 100, "102": 100},
            max_hp=100,
            finished=False,
            moves={},
        )
        self.sm = BattleSkillManager(self.session)

    def test_initial_blader_energy(self):
        self.assertEqual(self.sm.get_blader_energy("101"), 100)

    def test_immediate_deduction_and_affordability(self):
        # Slot 1 costs 25: 100 -> 75
        can, reason = self.sm.can_activate_blader_skill("101", 1)
        self.assertTrue(can)
        self.assertIsNone(reason)

        ok, msg = self.sm.select_blader_skill("101", 1)
        self.assertTrue(ok)
        self.assertEqual(self.sm.get_blader_energy("101"), 75)

        # Cannot activate a second Blader skill in the same round
        can2, reason2 = self.sm.can_activate_blader_skill("101", 1)
        self.assertFalse(can2)
        self.assertIn("already selected", reason2)

    def test_insufficient_energy_prevention(self):
        st = self.sm._state_for("101")
        st.blader_energy = 20  # less than 25

        can, reason = self.sm.can_activate_blader_skill("101", 1)
        self.assertFalse(can)
        self.assertIn("Need 25⚡", reason)

        ok, msg = self.sm.select_blader_skill("101", 1)
        self.assertFalse(ok)
        self.assertEqual(st.blader_energy, 20)  # Energy unchanged

    def test_no_double_deduction_on_round_begin(self):
        # Select Blader skill 1 (cost 25)
        ok, _ = self.sm.select_blader_skill("101", 1)
        self.assertTrue(ok)
        self.assertEqual(self.sm.get_blader_energy("101"), 75)

        # Begin round
        logs = []
        self.sm.begin_round(logs)
        # Blader energy must remain 75, NOT double-deducted to 50!
        self.assertEqual(self.sm.get_blader_energy("101"), 75)


class TestBitBeastSkillValidationAndDeduction(unittest.TestCase):
    def setUp(self):
        self.session = SimpleNamespace(
            round=1,
            players=[SimpleNamespace(id=101), SimpleNamespace(id=102)],
            blades={"101": {"type": "Attack", "name": "Dragoon V"}, "102": {"type": "Defense", "name": "Draciel V"}},
            avatar_cards={},
            hp={"101": 100, "102": 100},
            max_hp_per_player={"101": 100, "102": 100},
            max_hp=100,
            finished=False,
            moves={},
        )
        self.sm = BattleSkillManager(self.session)

    def test_turn_1_all_bit_beast_skills_disabled(self):
        self.sm.on_turn_start(1)
        self.assertEqual(self.sm.get_bit_beast_energy("101"), 15)

        # Skills cost 25, 50, 75. At 15 energy, none can be activated.
        for slot in (1, 2, 3):
            can, reason = self.sm.can_activate_bit_beast_skill("101", slot)
            self.assertFalse(can)
            self.assertIn("charging +15/turn", reason)

    def test_turn_2_affords_skill_1_only(self):
        self.sm.on_turn_start(1)
        self.sm.on_turn_start(2)
        self.assertEqual(self.sm.get_bit_beast_energy("101"), 30)

        # Skill 1 (25) is affordable
        can1, _ = self.sm.can_activate_bit_beast_skill("101", 1)
        self.assertTrue(can1)

        # Skill 2 (50) and 3 (75) are unaffordable
        can2, _ = self.sm.can_activate_bit_beast_skill("101", 2)
        can3, _ = self.sm.can_activate_bit_beast_skill("101", 3)
        self.assertFalse(can2)
        self.assertFalse(can3)

        # Immediate deduction: 30 -> 5
        ok, msg = self.sm.select_bit_beast_skill("101", 1)
        self.assertTrue(ok)
        self.assertEqual(self.sm.get_bit_beast_energy("101"), 5)

        # Duplicate in same round prevented
        can_again, reason_again = self.sm.can_activate_bit_beast_skill("101", 1)
        self.assertFalse(can_again)
        self.assertIn("already selected", reason_again)

    def test_independent_coexistence_with_blader_skill(self):
        # Charge to 60 energy
        for turn in range(1, 5):
            self.sm.on_turn_start(turn)
        self.assertEqual(self.sm.get_bit_beast_energy("101"), 60)
        self.assertEqual(self.sm.get_blader_energy("101"), 100)

        # Player activates BOTH Blader Skill 1 (cost 25) AND Bit Beast Skill 2 (cost 50)
        ok1, _ = self.sm.select_blader_skill("101", 1)
        ok2, _ = self.sm.select_bit_beast_skill("101", 2)

        self.assertTrue(ok1)
        self.assertTrue(ok2)
        self.assertEqual(self.sm.get_blader_energy("101"), 75)
        self.assertEqual(self.sm.get_bit_beast_energy("101"), 10)

        # Resolve round
        logs = []
        self.sm.begin_round(logs)
        self.assertTrue(any("Dragoon V: Storm Surge" in l for l in logs))


class TestSkillViews(unittest.TestCase):
    def setUp(self):
        self.session = SimpleNamespace(
            round=1,
            players=[SimpleNamespace(id=101), SimpleNamespace(id=102)],
            blades={"101": {"type": "Attack", "name": "Dragoon"}, "102": {"type": "Defense", "name": "Draciel"}},
            avatar_cards={},
            hp={"101": 100, "102": 100},
            max_hp_per_player={"101": 100, "102": 100},
            max_hp=100,
            finished=False,
            moves={},
        )
        self.sm = BattleSkillManager(self.session)
        self.session.skills_manager = self.sm

    def test_blader_view_initial_state(self):
        view = BladerSkillPicker(self.session, "101")
        # Player has 100 energy, so skills costing 25, 50, 75 are all enabled
        buttons = [item for item in view.children if hasattr(item, "disabled")]
        self.assertEqual(len(buttons), 3)
        self.assertFalse(buttons[0].disabled)
        self.assertFalse(buttons[1].disabled)
        self.assertFalse(buttons[2].disabled)

    def test_bit_beast_view_initial_state(self):
        # Bit Beast has 0 energy initially
        view = BitBeastSkillPicker(self.session, "101")
        buttons = [item for item in view.children if hasattr(item, "disabled")]
        self.assertEqual(len(buttons), 3)
        # All buttons must be disabled because 0 < 25
        self.assertTrue(buttons[0].disabled)
        self.assertTrue(buttons[1].disabled)
        self.assertTrue(buttons[2].disabled)

    def test_bit_beast_view_after_charging(self):
        # Charge to Turn 2 (30 energy)
        self.sm.on_turn_start(1)
        self.sm.on_turn_start(2)
        self.assertEqual(self.sm.get_bit_beast_energy("101"), 30)

        view = BitBeastSkillPicker(self.session, "101")
        buttons = [item for item in view.children if hasattr(item, "disabled")]
        # Button 1 (cost 25) enabled, Button 2 (cost 50) disabled, Button 3 (cost 75) disabled
        self.assertFalse(buttons[0].disabled)
        self.assertTrue(buttons[1].disabled)
        self.assertTrue(buttons[2].disabled)


class TestLiveBattleSessionIntegration(unittest.TestCase):
    def test_live_session_energy_charging_and_reset(self):
        s, ch, pa, pb = build_pvp_session()
        ka, kb = str(pa.id), str(pb.id)

        self.assertIsNotNone(s.skills_manager)
        # Starting energies
        self.assertEqual(s.skills_manager.get_blader_energy(ka), 100)
        self.assertEqual(s.skills_manager.get_bit_beast_energy(ka), 0)

        # Turn 1 start charging
        s.skills_manager.on_turn_start(1)
        self.assertEqual(s.skills_manager.get_bit_beast_energy(ka), 15)

        # A brand new session resets energy to fresh baseline
        s2, ch2, pa2, pb2 = build_pvp_session()
        ka2 = str(pa2.id)
        self.assertEqual(s2.skills_manager.get_blader_energy(ka2), 100)
        self.assertEqual(s2.skills_manager.get_bit_beast_energy(ka2), 0)

    def test_live_round_resolution_with_skills(self):
        s, ch, pa, pb = build_pvp_session()
        ka, kb = str(pa.id), str(pb.id)

        # Advance to Turn 2 so Bit Beast has 30 energy
        s.skills_manager.on_turn_start(1)
        s.round = 2
        s.skills_manager.on_turn_start(2)
        self.assertEqual(s.skills_manager.get_bit_beast_energy(ka), 30)
        self.assertEqual(s.skills_manager.get_blader_energy(ka), 100)

        # Player A activates Blader Skill 1 (25 cost) and Bit Beast Skill 1 (25 cost)
        ok1, _ = s.skills_manager.select_blader_skill(ka, 1)
        ok2, _ = s.skills_manager.select_bit_beast_skill(ka, 1)
        self.assertTrue(ok1)
        self.assertTrue(ok2)

        self.assertEqual(s.skills_manager.get_blader_energy(ka), 75)
        self.assertEqual(s.skills_manager.get_bit_beast_energy(ka), 5)

        # Play round with moves: Player A attacks, Player B defends
        asyncio.run(play_round(s, "attack", "defense"))

        # Verify round resolved and battle progressed
        self.assertGreaterEqual(s.round, 3)
        # Verify Player A blader energy remains 75 (not double deducted)
        self.assertEqual(s.skills_manager.get_blader_energy(ka), 75)
        # Bit Beast energy should have charged for round 3 (5 + 15 = 20)
        self.assertEqual(s.skills_manager.get_bit_beast_energy(ka), 20)


class TestNewBitBeastAvatarsAndShop(unittest.TestCase):
    def setUp(self):
        from cogs.avatar.avatar_engine import avatar_engine
        avatar_engine.load()
        self.engine = avatar_engine

    def test_all_four_bit_beasts_exist_and_validate(self):
        names = ["Wonder Valkyrie", "Dragoon", "Driger", "Dranzer"]
        avatars_by_name = {a["name"]: a for a in self.engine.get_all_avatars()}
        for name in names:
            self.assertIn(name, avatars_by_name, f"{name} should be registered in avatar_engine")
            card = avatars_by_name[name]
            self.assertEqual(card["rarity"], "Bit Beast")
            self.assertTrue(card.get("active_battle_skills"))
            skills = card.get("skills", [])
            self.assertEqual(len(skills), 3, f"{name} should have exactly 3 skills")
            self.assertEqual(skills[0]["cost"], 25)
            self.assertEqual(skills[1]["cost"], 50)
            self.assertEqual(skills[2]["cost"], 75)

    def test_bit_beast_pack_in_shop(self):
        from cogs.avatar.avatar_shop import (
            PACK_POOL,
            PACK_GUARANTEE,
            PACK_PRICE,
            PACK_DISPLAY,
            PACK_EMOJI,
            PACK_PULLS,
            DUPE_REFUND_RATE,
        )
        self.assertIn("bit_beast", PACK_POOL)
        self.assertEqual(PACK_POOL["bit_beast"], ["Bit Beast"])
        self.assertEqual(PACK_GUARANTEE["bit_beast"], "Bit Beast")
        self.assertGreater(PACK_PRICE["bit_beast"], 0)
        self.assertEqual(PACK_DISPLAY["bit_beast"], "Bit Beast")
        self.assertEqual(PACK_EMOJI["bit_beast"], "🐉")
        self.assertEqual(PACK_PULLS["bit_beast"], 1)
        self.assertIn("Bit Beast", DUPE_REFUND_RATE)

    def test_bit_beast_signature_skills_retrieval(self):
        # 1. Equipped Wonder Valkyrie card
        card_wv = self.engine.get_avatar("avatar_bb_wonder_valkyrie")
        session_wv = SimpleNamespace(
            round=1,
            players=[SimpleNamespace(id=101), SimpleNamespace(id=102)],
            blades={"101": {"type": "Attack", "name": "Brave Valkyrie"}, "102": {"type": "Defense"}},
            avatar_cards={"101": card_wv, "102": {}},
            hp={"101": 100, "102": 100},
            max_hp_per_player={"101": 100, "102": 100},
            max_hp=100,
            finished=False,
            moves={},
        )
        sm_wv = BattleSkillManager(session_wv)
        bb_skills = sm_wv.get_bit_beast_skills("101")
        self.assertEqual([s["name"] for s in bb_skills], ["Wonder Attack", "Wonder Reboot", "Valkyrie Winged Storm"])
        blader_skills = sm_wv.get_blader_skills("101")
        self.assertEqual([s["name"] for s in blader_skills], ["Blader Focus", "Tactical Guard", "Blader's Awakening"])

        # 2. Equipped Dragoon card
        card_dr = self.engine.get_avatar("avatar_bb_dragoon")
        session_dr = SimpleNamespace(
            round=1,
            players=[SimpleNamespace(id=101), SimpleNamespace(id=102)],
            blades={"101": {"type": "Attack", "name": "Dragoon Fantom"}, "102": {"type": "Defense"}},
            avatar_cards={"101": card_dr, "102": {}},
            hp={"101": 100, "102": 100},
            max_hp_per_player={"101": 100, "102": 100},
            max_hp=100,
            finished=False,
            moves={},
        )
        sm_dr = BattleSkillManager(session_dr)
        bb_skills_dr = sm_dr.get_bit_beast_skills("101")
        self.assertEqual([s["name"] for s in bb_skills_dr], ["Hyper Tornado", "Storm Surge", "Galaxy Storm"])

        # 3. Driger
        card_dg = self.engine.get_avatar("avatar_bb_driger")
        session_dg = SimpleNamespace(
            round=1,
            players=[SimpleNamespace(id=101), SimpleNamespace(id=102)],
            blades={"101": {"type": "Balance", "name": "Driger V"}, "102": {"type": "Defense"}},
            avatar_cards={"101": card_dg, "102": {}},
            hp={"101": 100, "102": 100},
            max_hp_per_player={"101": 100, "102": 100},
            max_hp=100,
            finished=False,
            moves={},
        )
        sm_dg = BattleSkillManager(session_dg)
        bb_skills_dg = sm_dg.get_bit_beast_skills("101")
        self.assertEqual([s["name"] for s in bb_skills_dg], ["Tiger Claw", "Vulcan Claw", "Thunder Slash Claw"])

        # 4. Dranzer
        card_dz = self.engine.get_avatar("avatar_bb_dranzer")
        session_dz = SimpleNamespace(
            round=1,
            players=[SimpleNamespace(id=101), SimpleNamespace(id=102)],
            blades={"101": {"type": "Balance", "name": "Dranzer Spiral"}, "102": {"type": "Defense"}},
            avatar_cards={"101": card_dz, "102": {}},
            hp={"101": 100, "102": 100},
            max_hp_per_player={"101": 100, "102": 100},
            max_hp=100,
            finished=False,
            moves={},
        )
        sm_dz = BattleSkillManager(session_dz)
        bb_skills_dz = sm_dz.get_bit_beast_skills("101")
        self.assertEqual([s["name"] for s in bb_skills_dz], ["Flame Saber", "Dranzer Rebirth", "Plasma Saber"])

    def test_bit_beast_combat_effects(self):
        card_dz = self.engine.get_avatar("avatar_bb_dranzer")
        session = SimpleNamespace(
            round=1,
            players=[SimpleNamespace(id=101), SimpleNamespace(id=102)],
            blades={"101": {"type": "Balance", "name": "Dranzer"}, "102": {"type": "Defense"}},
            avatar_cards={"101": card_dz, "102": {}},
            hp={"101": 50, "102": 100},
            max_hp_per_player={"101": 100, "102": 100},
            max_hp=100,
            finished=False,
            moves={"101": "attack", "102": "defense"},
        )
        sm = BattleSkillManager(session)
        # Advance turn so Dranzer has 60 energy
        for t in range(1, 5):
            sm.on_turn_start(t)
        self.assertEqual(sm.get_bit_beast_energy("101"), 60)

        # Select Dranzer Rebirth (cost 50: 40 shield and 25 heal)
        ok, msg = sm.select_bit_beast_skill("101", 2)
        self.assertTrue(ok)
        self.assertEqual(sm.get_bit_beast_energy("101"), 10)

        logs = []
        sm.begin_round(logs)

        # Check heal landed: 50 + 25 = 75
        self.assertEqual(session.hp["101"], 75)
        # Check shield landed: 40 HP
        shield_effect = sm.effect("101", "shield")
        self.assertIsNotNone(shield_effect)
        self.assertEqual(shield_effect.get("hp"), 40)

    def test_dual_equipment_system(self):
        import utils.database as db
        from cogs.avatar import avatar_engine

        user_id = 999888777
        # Initialize profile with both cards
        prof = {
            "inventory": [],
            "avatar_inventory": ["avatar_bb_wonder_valkyrie", "avatar_s107"],
            "equipped_avatar": None,
            "equipped_bit_beast": None,
        }
        db.USER_STORE.put_one(str(user_id), prof)

        # 1. Equip Blader via smart equip
        ok, msg = asyncio.run(avatar_engine.equip(user_id, "avatar_s107"))
        self.assertTrue(ok)
        p1 = db._get_user_sync(user_id)
        self.assertEqual(p1["equipped_avatar"], "avatar_s107")
        self.assertIsNone(p1["equipped_bit_beast"])

        # 2. Equip Bit Beast via smart equip (should NOT unequip Blader!)
        ok, msg = asyncio.run(avatar_engine.equip(user_id, "avatar_bb_wonder_valkyrie"))
        self.assertTrue(ok)
        p2 = db._get_user_sync(user_id)
        self.assertEqual(p2["equipped_avatar"], "avatar_s107")
        self.assertEqual(p2["equipped_bit_beast"], "avatar_bb_wonder_valkyrie")

        # 3. Unequip Blader (should NOT unequip Bit Beast!)
        ok, msg = asyncio.run(avatar_engine.unequip_blader(user_id))
        self.assertTrue(ok)
        p3 = db._get_user_sync(user_id)
        self.assertIsNone(p3["equipped_avatar"])
        self.assertEqual(p3["equipped_bit_beast"], "avatar_bb_wonder_valkyrie")

        # 4. Re-equip Blader, then unequip Bit Beast (should leave Blader equipped!)
        asyncio.run(avatar_engine.equip_blader(user_id, "avatar_s107"))
        ok, msg = asyncio.run(avatar_engine.unequip_bit_beast(user_id))
        self.assertTrue(ok)
        p4 = db._get_user_sync(user_id)
        self.assertEqual(p4["equipped_avatar"], "avatar_s107")
        self.assertIsNone(p4["equipped_bit_beast"])

    def test_combined_avatar_bonuses(self):
        from cogs.avatar.avatar_engine import AvatarBonuses, combine_avatar_bonuses

        b1 = AvatarBonuses(attack_flat=10, defence_flat=5, crit_percent=0.10)
        b2 = AvatarBonuses(attack_flat=15, defence_flat=10, stamina_flat=20)

        combined = combine_avatar_bonuses(b1, b2)
        self.assertEqual(combined.attack_flat, 25)
        self.assertEqual(combined.defence_flat, 15)
        self.assertEqual(combined.stamina_flat, 20)
        self.assertEqual(combined.crit_percent, 0.10)

    def test_inventory_ui_bladers_and_bit_beasts(self):
        import cogs.ui.inventory_ui as ui
        import utils.database as db

        user_id = 999888666
        prof = {
            "inventory": [],
            "parts": [],
            "equipped_parts": [],
            "avatar_inventory": ["avatar_bb_wonder_valkyrie", "avatar_s107"],
            "equipped_avatar": "avatar_s107",
            "equipped_bit_beast": "avatar_bb_wonder_valkyrie",
        }
        db.USER_STORE.put_one(str(user_id), prof)

        # Check CATEGORIES includes both
        cat_keys = [k for k, _ in ui.CATEGORIES]
        self.assertIn("blader", cat_keys)
        self.assertIn("bit_beast", cat_keys)

        # Create InventoryView and load cache
        member = SimpleNamespace(id=user_id, display_name="DualTester")
        view = ui.InventoryView(member, member)
        asyncio.run(view._load_cache())

        # Check blader cache
        blader_items = view._cache.get("blader", [])
        self.assertTrue(any(it["id"] == "avatar_s107" for it in blader_items))
        self.assertFalse(any(it["id"] == "avatar_bb_wonder_valkyrie" for it in blader_items))

        # Check bit beast cache
        bb_items = view._cache.get("bit_beast", [])
        self.assertTrue(any(it["id"] == "avatar_bb_wonder_valkyrie" for it in bb_items))
        self.assertFalse(any(it["id"] == "avatar_s107" for it in bb_items))

        # Check icons
        self.assertEqual(ui.InventoryView._icon({"kind": "blader"}), "👤")
        self.assertEqual(ui.InventoryView._icon({"kind": "bit_beast"}), "🐉")

    def test_simultaneous_blader_and_bit_beast_battle_skills(self):
        card_blader = self.engine.get_avatar("avatar_s107")
        card_bb = self.engine.get_avatar("avatar_bb_wonder_valkyrie")

        session = SimpleNamespace(
            round=1,
            players=[SimpleNamespace(id=301), SimpleNamespace(id=302)],
            blades={"301": {"type": "Attack", "name": "Victory Valkyrie"}, "302": {"type": "Defense"}},
            avatar_cards={"301": card_blader, "302": {}},
            bit_beast_cards={"301": card_bb, "302": {}},
            hp={"301": 100, "302": 100},
            max_hp_per_player={"301": 100, "302": 100},
            max_hp=100,
            finished=False,
            moves={"301": "attack", "302": "defense"},
        )
        sm = BattleSkillManager(session)

        # Blader skills should come from Valt Aoi
        b_skills = sm.get_blader_skills("301")
        self.assertEqual(len(b_skills), 3)
        self.assertEqual(b_skills[0]["type"], "blader")

        # Bit Beast skills should come from Wonder Valkyrie
        bb_skills = sm.get_bit_beast_skills("301")
        self.assertEqual(len(bb_skills), 3)
        self.assertEqual(bb_skills[0]["name"], "Wonder Attack")
        self.assertEqual(bb_skills[1]["name"], "Wonder Reboot")
        self.assertEqual(bb_skills[2]["name"], "Valkyrie Winged Storm")

        # Advance turns to have 50 Bit Beast energy
        for t in range(1, 4):
            sm.on_turn_start(t)
        self.assertEqual(sm.get_bit_beast_energy("301"), 45)
        sm.states["301"].bit_beast_energy = 50

        # Activate BOTH Blader Skill and Bit Beast Skill simultaneously!
        ok_b, _ = sm.select_blader_skill("301", 1)
        ok_bb, _ = sm.select_bit_beast_skill("301", 1)
        self.assertTrue(ok_b)
        self.assertTrue(ok_bb)

        # Both skills are committed for round 1
        st = sm.states["301"]
        self.assertEqual(st.blader_pending, 1)
        self.assertEqual(st.bit_beast_pending, 1)

    def test_in_battle_skill_activation_updates_avatar_bonuses_and_rules(self):
        from tools import sim_story as H
        from cogs.battle.boss import boss_battle as BB

        async def run_async():
            self.engine.load()
            p1 = H.FakePlayer(101, "Player 1")
            p2 = H.FakePlayer(102, "Player 2")
            H.seed_profile(101, equipped_avatar="avatar_x002", avatar_skill={"avatar_x002": 3})  # Argus
            H.seed_profile(102)
            blade = {"name": "Test", "type": "Balance", "stats": {"attack": 100, "defense": 100, "stamina": 100, "special": 100, "hp": 100}, "abilities": []}
            s = await H.BattleSession.create(None, H.FakeChannel(), p1, p2, blade, blade, ranked=False)

            # PvP/Story must NOT pre-activate any Blader skill from ;ainfo / ;askill at battle start
            self.assertEqual(s.avatar_skill_slots["101"], 0)
            self.assertEqual(s.avatar_bonuses["101"].crit_percent, 0)
            self.assertEqual(s.avatar_bonuses["101"].attack_percent, 0)
            self.assertEqual(s.avatar_bonuses["101"].immortal_rounds, 0)

            # Player activates skill 2 (Piercing Gaze: crit_percent=0.4, gauge_on_crit=50) in battle
            ok, msg = s.skills_manager.select_blader_skill("101", 2)
            self.assertTrue(ok)
            self.assertEqual(s.avatar_skill_slots["101"], 2)

            logs = []
            s.moves = {"101": "attack", "102": "defense"}
            s.skills_manager.begin_round(logs)

            # Check bonuses dynamically updated to skill 2 for round 1
            self.assertEqual(s.avatar_skill_slots["101"], 2)
            self.assertEqual(s.avatar_bonuses["101"].crit_percent, 0.4)
            self.assertEqual(s.avatar_bonuses["101"].gauge_on_crit, 50.0)
            self.assertEqual(s.avatar_bonuses["101"].attack_percent, 0)

            # End of Round 1: 2-round window must still remain active for Round 2
            end_logs_r1 = []
            s.skills_manager.end_round(end_logs_r1)
            self.assertEqual(s.avatar_skill_slots["101"], 2)
            self.assertEqual(s.avatar_bonuses["101"].crit_percent, 0.4)

            # Round 2 resolves, then at end of Round 2 the 2-round window expires
            s.round = 2
            s.moves = {"101": "attack", "102": "defense"}
            s.skills_manager.begin_round([])
            self.assertEqual(s.avatar_bonuses["101"].crit_percent, 0.4)
            end_logs_r2 = []
            s.skills_manager.end_round(end_logs_r2)
            self.assertEqual(s.avatar_skill_slots["101"], 0)
            self.assertEqual(s.avatar_bonuses["101"].crit_percent, 0)
            self.assertEqual(s.avatar_bonuses["101"].gauge_on_crit, 0)
            self.assertTrue(any("wore off" in line for line in end_logs_r2))

            # Boss Battles still honor the ;askill standing pick
            with patch.object(BB.bcopy, "equipped_blade", return_value=(blade, None)):
                boss_fighter, _ = await BB._player_fighter(101)
            self.assertEqual(boss_fighter.avatar_skill_slot, 3)

            # Now test Valt Aoi rule-based activation & 2-round expiry
            H.seed_profile(101, equipped_avatar="avatar_s107", avatar_skill={"avatar_s107": 1})  # Valt Aoi
            s2 = await H.BattleSession.create(None, H.FakeChannel(), p1, p2, blade, blade, ranked=False)
            self.assertEqual(s2.avatar_skill_slots["101"], 0)
            self.assertEqual(s2.ability._avatar_rules_for("101"), [])

            # Select skill 2 (Brave Sword) in battle
            ok2, _ = s2.skills_manager.select_blader_skill("101", 2)
            self.assertTrue(ok2)
            s2.moves = {"101": "attack", "102": "defense"}
            s2.skills_manager.begin_round([])

            # Rules active in Round 1 and Round 2, then revert to [] after Round 2
            self.assertEqual([r["_name"] for _, r in s2.ability._avatar_rules_for("101")], ["Brave Sword", "Brave Sword"])
            s2.skills_manager.end_round([])
            self.assertEqual([r["_name"] for _, r in s2.ability._avatar_rules_for("101")], ["Brave Sword", "Brave Sword"])
            s2.round = 2
            s2.skills_manager.begin_round([])
            s2.skills_manager.end_round([])
            self.assertEqual(s2.avatar_skill_slots["101"], 0)
            self.assertEqual(s2.ability._avatar_rules_for("101"), [])

            # Test stability skill delta (Abyssal Warden slot 2: +30% stability) activates for 2 rounds and reverts
            H.seed_profile(101, equipped_avatar="avatar_m002")
            s3 = await H.BattleSession.create(None, H.FakeChannel(), p1, p2, blade, blade, ranked=False)
            base_stab_max = s3.stability_manager.max["101"]
            ok3, _ = s3.skills_manager.select_blader_skill("101", 2)
            self.assertTrue(ok3)
            s3.moves = {"101": "defense", "102": "attack"}
            s3.skills_manager.begin_round([])
            self.assertGreater(s3.stability_manager.max["101"], base_stab_max)
            s3.skills_manager.end_round([])
            self.assertGreater(s3.stability_manager.max["101"], base_stab_max)
            s3.round = 2
            s3.skills_manager.begin_round([])
            s3.skills_manager.end_round([])
            self.assertEqual(s3.stability_manager.max["101"], base_stab_max)

            # Test Dyrroth defence break activated mid-battle on Round 4 works for Rounds 4 and 5 then expires
            from cogs.battle import avatar_combat as AVC
            H.seed_profile(101, equipped_avatar="avatar_x003")
            s4 = await H.BattleSession.create(None, H.FakeChannel(), p1, p2, blade, blade, ranked=False)
            s4.round = 4
            ok4, _ = s4.skills_manager.select_blader_skill("101", 2)
            self.assertTrue(ok4)
            s4.moves = {"101": "attack", "102": "defense"}
            s4.skills_manager.begin_round([])
            broken_r4, _ = AVC.apply_defence_break(s4, "101", {"defense": 100})
            self.assertLess(broken_r4["defense"], 100)
            s4.skills_manager.end_round([])
            s4.round = 5
            s4.skills_manager.begin_round([])
            broken_r5, _ = AVC.apply_defence_break(s4, "101", {"defense": 100})
            self.assertLess(broken_r5["defense"], 100)
            s4.skills_manager.end_round([])
            s4.round = 6
            expired_r6, _ = AVC.apply_defence_break(s4, "101", {"defense": 100})
            self.assertEqual(expired_r6["defense"], 100)

        asyncio.run(run_async())

    def test_ainfo_does_not_preselect_skill_slot_and_keeps_skill_level_up(self):
        from cogs.avatar.avatar_shop import AvatarShop
        from cogs.avatar.avatar_progression_ui import ProgressionView, ActionSelect
        from utils import avatar_info_card as AIC

        async def run_async():
            self.engine.load()
            card = self.engine.get_avatar("avatar_x002")
            profile = {"coins": 500000, "avatar_inventory": ["avatar_x002"], "equipped_avatar": "avatar_x002", "avatar_skill": {"avatar_x002": 2}}
            fake = SimpleNamespace(
                bot=None,
                _resolve_avatar_query=lambda q: card,
                _get_owned_avatar_ids=lambda uid: ["avatar_x002"],
                _get_equipped_id=AsyncMock(return_value="avatar_x002"),
            )
            ctx = SimpleNamespace(author=SimpleNamespace(id=101), send=AsyncMock())
            with patch("utils.database.get_user", AsyncMock(return_value=profile)), \
                 patch.object(AIC, "render_avatar_info_card", return_value=None) as render_mock:
                await AvatarShop.avatar_info.callback(fake, ctx, query="Argus")
            self.assertEqual(render_mock.call_args.kwargs["active_skill_slot"], 0)
            view = ctx.send.call_args.kwargs["view"]
            self.assertIsInstance(view, ProgressionView)
            self.assertEqual(view.active_slot, 0)
            menu = next(c for c in view.children if isinstance(c, ActionSelect))
            self.assertIn("skills", [o.value for o in menu.options])

        asyncio.run(run_async())

    def test_cannot_reuse_active_blader_skill_until_it_ends_or_is_replaced(self):
        from tools import sim_story as H

        async def run_async():
            self.engine.load()
            p1 = H.FakePlayer(101, "Player 1")
            p2 = H.FakePlayer(102, "Player 2")
            H.seed_profile(101, equipped_avatar="avatar_s107")  # Valt Aoi (costs 25 / 50 / 75)
            H.seed_profile(102)
            blade = {"name": "Test", "type": "Balance", "stats": {"attack": 100, "defense": 100, "stamina": 100, "special": 100, "hp": 100}, "abilities": []}

            # Path A: Use Skill 1 in Round 1 -> blocked in Round 2 (while active), allowed in Round 3 after expiry
            s = await H.BattleSession.create(None, H.FakeChannel(), p1, p2, blade, blade, ranked=False)
            ok1, _ = s.skills_manager.select_blader_skill("101", 1)
            self.assertTrue(ok1)
            s.moves = {"101": "attack", "102": "defense"}
            s.skills_manager.begin_round([])
            s.skills_manager.end_round([])

            s.round = 2
            s.moves = {"101": None, "102": None}
            can_r2_s1, reason_r2 = s.skills_manager.can_activate_blader_skill("101", 1)
            self.assertFalse(can_r2_s1)
            self.assertIn("still active", reason_r2)
            ok_dup, _ = s.skills_manager.select_blader_skill("101", 1)
            self.assertFalse(ok_dup)
            self.assertEqual(s.skills_manager.get_blader_energy("101"), 75)

            # Other skills (2 and 3) remain usable in Round 2; picker shows Skill 1 disabled (Active)
            self.assertTrue(s.skills_manager.can_activate_blader_skill("101", 2)[0])
            self.assertTrue(s.skills_manager.can_activate_blader_skill("101", 3)[0])
            picker_r2 = BladerSkillPicker(s, "101")
            buttons_r2 = [c for c in picker_r2.children if hasattr(c, "disabled")]
            self.assertTrue(buttons_r2[0].disabled)
            self.assertIn("Active", buttons_r2[0].label)
            self.assertFalse(buttons_r2[1].disabled)
            self.assertFalse(buttons_r2[2].disabled)

            # Resolve Round 2 without switching skills -> Skill 1 expires -> usable again in Round 3
            s.moves = {"101": "attack", "102": "defense"}
            s.skills_manager.begin_round([])
            s.skills_manager.end_round([])
            s.round = 3
            s.moves = {"101": None, "102": None}
            self.assertTrue(s.skills_manager.can_activate_blader_skill("101", 1)[0])
            picker_r3 = BladerSkillPicker(s, "101")
            buttons_r3 = [c for c in picker_r3.children if hasattr(c, "disabled")]
            self.assertFalse(buttons_r3[0].disabled)

            # Path B: Switch to Skill 2 in Round 2 while Skill 1 is active -> Skill 2 becomes active/locked in Round 3,
            # while Skill 1 (ended when replaced) becomes usable again in Round 3!
            s2 = await H.BattleSession.create(None, H.FakeChannel(), p1, p2, blade, blade, ranked=False)
            self.assertTrue(s2.skills_manager.select_blader_skill("101", 1)[0])
            s2.moves = {"101": "attack", "102": "defense"}
            s2.skills_manager.begin_round([])
            s2.skills_manager.end_round([])

            s2.round = 2
            s2.moves = {"101": "attack", "102": "defense"}
            self.assertTrue(s2.skills_manager.select_blader_skill("101", 2)[0])  # energy: 75 -> 25
            s2.skills_manager.begin_round([])
            s2.skills_manager.end_round([])

            s2.round = 3
            s2.moves = {"101": None, "102": None}
            self.assertEqual(s2.skills_manager.get_blader_energy("101"), 25)
            can_r3_s2, reason_r3_s2 = s2.skills_manager.can_activate_blader_skill("101", 2)
            self.assertFalse(can_r3_s2)
            self.assertIn("still active", reason_r3_s2)
            self.assertTrue(s2.skills_manager.can_activate_blader_skill("101", 1)[0])
            ok_r3_s1, _ = s2.skills_manager.select_blader_skill("101", 1)
            self.assertTrue(ok_r3_s1)

        asyncio.run(run_async())


if __name__ == "__main__":
    unittest.main()
