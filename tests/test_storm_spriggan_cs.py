"""Tests for Storm Spriggan CS, Corruption Boost, stealth gating, and /admin controls."""
from __future__ import annotations

import asyncio
import copy
import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from cogs.abilities.ability_engine import AbilityEngine
from cogs.admin import actions as A
from cogs.admin.panel import AdminCog
from cogs.battle import corruption as C
from cogs.battle.attack_manager import AttackManager
from cogs.battle.purification import effective_stats
from cogs.battle.status_manager import StatusManager
from cogs.core.constants import MOVE_ATTACK, MOVE_DEFENSE, MOVE_SPECIAL
from cogs.economy.profile import ProfileCog
from utils import image_generator as IG
from utils import info_card as IC
from utils.character_registry import REGISTRY


def _storm_spriggan() -> dict:
    blade = REGISTRY.find_bey("Storm Spriggan")
    assert blade is not None
    return copy.deepcopy(blade)


def _dummy_opponent() -> dict:
    return copy.deepcopy(REGISTRY.find_bey("Victory Valkyrie") or REGISTRY.find_bey("Storm Spriggan X"))


class _DummySession:
    def __init__(self, p1_id: str, b1: dict, p2_id: str = "999002", b2: dict | None = None):
        b2 = b2 or _dummy_opponent()
        self.players = [
            SimpleNamespace(id=int(p1_id), display_name="Blader1"),
            SimpleNamespace(id=int(p2_id), display_name="Blader2"),
        ]
        self.blades = {p1_id: b1, p2_id: b2}
        self.hp = {p1_id: 2000, p2_id: 2000}
        self.max_hp = 2000
        self.max_hp_per_player = {p1_id: 2000, p2_id: 2000}
        self.stat_mult = {p1_id: 1.0, p2_id: 1.0}
        self.part_deltas = {p1_id: {}, p2_id: {}}
        self.avatar_bonuses = {}
        self.bey_levels = {p1_id: 1, p2_id: 1}
        self.battle_stats = {
            p1_id: dict(b1.get("stats", {})),
            p2_id: dict(b2.get("stats", {})),
        }
        self.special_stats = {
            p1_id: int((b1.get("stats") or {}).get("special", 0)),
            p2_id: int((b2.get("stats") or {}).get("special", 0)),
        }
        self.round = 1
        self.moves = {p1_id: None, p2_id: None}
        self.finished = False
        self.type_gimmicks = None
        self.type_mods = {}
        self.defer_landed_hit_effects = False
        self.status = StatusManager(self)
        self.chain_handler = MagicMock()
        self.chain_handler.resolve.return_value = []
        self.stability_manager = MagicMock()
        self.stability_manager.apply_clash_penalty.return_value = []
        self.stability_manager.apply_attack_cost.return_value = []
        self.stability_manager.apply_counter_penalty.return_value = []
        self.stability_manager.is_effects_active.return_value = False
        self.stability_manager.check_ring_out.return_value = False
        self.stability_manager.stability = {p1_id: 100, p2_id: 100}
        self.stability_manager.max = {p1_id: 100, p2_id: 100}
        self.stamina_manager = MagicMock()
        self.stamina_manager.gauge = {p1_id: 150, p2_id: 150}
        self.stamina_manager.stamina = {p1_id: 8.0, p2_id: 8.0}
        self.defense_manager = MagicMock()
        self.defense_manager.preprocess_defender_stats.side_effect = (
            lambda mkey, okey, mblade, oblade, ostats, **kw: (ostats, [])
        )
        self.ability = AbilityEngine(self)
        self.attack_manager = AttackManager(self)
        C.init_session(self)

    def _is_npc(self, _pid) -> bool:
        return False


class StormSprigganCSTests(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._orig_state_path = A.STATE_PATH
        A.STATE_PATH = os.path.join(self._tmpdir.name, "admin_state.json")
        A.reload_state()
        self.granted_id = 555000111
        self.ungranted_id = 555000222
        self.owner_id = A.MASTER_ID

    def tearDown(self):
        A.STATE_PATH = self._orig_state_path
        A.reload_state()
        self._tmpdir.cleanup()

    def test_base_json_untouched_and_asset_key_normalization(self):
        with open("beys/storm_spriggan.json", "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        self.assertEqual(raw["name"], "Storm Spriggan")
        self.assertEqual(raw["special_move"]["name"], "Counter Break")
        self.assertEqual(IG._norm_name("Storm Spriggan CS"), "storm spriggan cs")
        self.assertEqual(IG._norm_name("storm_spriggan_cs.png"), "storm spriggan cs")
        self.assertEqual(IC._norm("Storm Spriggan CS"), "storm spriggan cs")
        self.assertEqual(IC._norm("storm_spriggan_cs.webp"), "storm spriggan cs")

    def test_admin_grant_revoke_and_stealth_info_gating(self):
        self.assertTrue(A.has_corruption_access(self.owner_id))
        self.assertFalse(A.has_corruption_access(self.granted_id))
        self.assertFalse(A.has_corruption_access(self.ungranted_id))

        res_grant = asyncio.run(
            A.run("corruption_grant", A.ActionCtx(invoker_id=self.owner_id, target_id=self.granted_id))
        )
        self.assertTrue(res_grant.ok)
        self.assertTrue(A.has_corruption_access(self.granted_id))

        # Prefix ;admin system corruption silent for non-owner, works for owner
        cog = AdminCog(bot=MagicMock())
        unauth_ctx = SimpleNamespace(author=SimpleNamespace(id=self.ungranted_id, roles=[]), send=AsyncMock(), guild=None)
        asyncio.run(AdminCog.admin_system_corruption.callback(cog, unauth_ctx, "grant", str(self.ungranted_id)))
        unauth_ctx.send.assert_not_called()
        self.assertFalse(A.has_corruption_access(self.ungranted_id))

        owner_ctx = SimpleNamespace(author=SimpleNamespace(id=self.owner_id, roles=[]), send=AsyncMock(), guild=None)
        asyncio.run(AdminCog.admin_system_corruption.callback(cog, owner_ctx, "list", ""))
        owner_ctx.send.assert_awaited_once()

        # ;info Storm Spriggan CS stealth gating: zero response for ungranted user (even quoted)
        prof_cog = ProfileCog(bot=MagicMock())
        prof_cog._send_bey_card = AsyncMock()
        for q in ("Storm Spriggan CS", '"Storm Spriggan CS"'):
            ctx_ungranted = SimpleNamespace(author=SimpleNamespace(id=self.ungranted_id), send=AsyncMock())
            asyncio.run(ProfileCog.beypedia.callback(prof_cog, ctx_ungranted, name=q))
            ctx_ungranted.send.assert_not_called()
            prof_cog._send_bey_card.assert_not_called()

        # Granted user gets the Storm Spriggan CS card without mutating registry
        ctx_granted = SimpleNamespace(author=SimpleNamespace(id=self.granted_id), send=AsyncMock())
        asyncio.run(ProfileCog.beypedia.callback(prof_cog, ctx_granted, name="storm_spriggan_cs"))
        prof_cog._send_bey_card.assert_awaited_once()
        sent_blade = prof_cog._send_bey_card.call_args[0][1]
        self.assertEqual(sent_blade["name"], "Storm Spriggan CS")
        self.assertEqual(sent_blade["special_move"]["name"], "Abyssal Counter Break")
        self.assertEqual(REGISTRY.find_bey("Storm Spriggan")["name"], "Storm Spriggan")

        # Revoke works cleanly
        res_rev = asyncio.run(
            A.run("corruption_revoke", A.ActionCtx(invoker_id=self.owner_id, target_id=self.granted_id))
        )
        self.assertTrue(res_rev.ok)
        self.assertFalse(A.has_corruption_access(self.granted_id))

    def test_single_bey_scope_and_five_hit_unlock_once_per_battle(self):
        A.grant_corruption_access(self.granted_id)
        # Storm Spriggan X does not qualify
        sx = copy.deepcopy(REGISTRY.find_bey("Storm Spriggan X"))
        sess_x = _DummySession(str(self.granted_id), sx)
        self.assertIsNone(C.state_for(sess_x, str(self.granted_id)))

        # Ungranted Storm Spriggan does not qualify
        sess_no = _DummySession(str(self.ungranted_id), _storm_spriggan())
        self.assertIsNone(C.state_for(sess_no, str(self.ungranted_id)))

        # Granted Storm Spriggan unlocks at 5 total hits (dealt + received)
        p1 = str(self.granted_id)
        p2 = "999002"
        sess = _DummySession(p1, _storm_spriggan(), p2)
        logs: list[str] = []
        # 2 rounds * (1 dealt + 1 received) = 4 hits -> still locked
        for _ in range(2):
            C.record_round_hits(sess, p1, p2, MOVE_ATTACK, MOVE_ATTACK, {p1: 50, p2: 50}, 0, 0, logs)
        self.assertEqual(C.state_for(sess, p1)["hits_count"], 4)
        self.assertFalse(C.can_activate_stage1(sess, p1))
        self.assertIsNone(C.active_button_for(sess))

        # 1 more hit -> 5 hits -> unlocked!
        C.record_round_hits(sess, p1, p2, MOVE_ATTACK, MOVE_DEFENSE, {p1: 20, p2: 0}, 0, 0, logs)
        self.assertEqual(C.state_for(sess, p1)["hits_count"], 5)
        self.assertTrue(C.can_activate_stage1(sess, p1))
        self.assertEqual(C.active_button_for(sess), (p1, "stage1"))

        ok, _, embed = C.activate_stage1(sess, p1)
        self.assertTrue(ok)
        self.assertIsNotNone(embed)
        self.assertFalse(C.can_activate_stage1(sess, p1))
        self.assertEqual(C.active_button_for(sess), (p1, "stage2"))

    def test_dynamic_stats_no_stacking_moveset_and_5x_reflection(self):
        A.grant_corruption_access(self.granted_id)
        p1 = str(self.granted_id)
        p2 = "999002"
        sess = _DummySession(p1, _storm_spriggan(), p2)
        base_eff = effective_stats(sess, p1)

        # Activate Stage 1 directly after unlocking
        C.state_for(sess, p1)["unlocked"] = True
        ok, _, _ = C.activate_stage1(sess, p1)
        self.assertTrue(ok)
        self.assertEqual(sess.blades[p1]["name"], "Storm Spriggan CS")
        self.assertEqual(sess.blades[p1]["active_asset_name"], "storm_spriggan_cs")

        # Repeated effective_stats ticks never compound Stage 1 (+50%)
        s1_a = effective_stats(sess, p1)
        s1_b = effective_stats(sess, p1)
        self.assertEqual(s1_a, s1_b)
        for stat in ("attack", "defense", "stamina"):
            self.assertAlmostEqual(s1_a[stat], base_eff[stat] * 1.5, places=4)

        # Normal Spriggan Layer heal is suppressed while corrupted
        _, _, win_logs = sess.ability.apply(p1, p2, sess.blades[p1], sess.blades[p2], MOVE_ATTACK, "win", 50, 0)
        self.assertFalse(any("Spriggan Layer" in l for l in win_logs))

        # Corrupted moveset 2x power: Crimson Eclipse Launch (Attack) & Shadow Crux Overdrive (Defense counter)
        sess_base = _DummySession(p1, _storm_spriggan(), p2)
        dmg_norm, _, _, _ = sess_base.attack_manager.resolve_pair(
            p1, p2, MOVE_ATTACK, MOVE_ATTACK, sess_base.blades[p1], sess_base.blades[p2], base_eff, effective_stats(sess_base, p2)
        )
        # Compare Attack power with same effective stats to isolate 2x move strength
        dmg_corr, _, _, _ = sess.attack_manager.resolve_pair(
            p1, p2, MOVE_ATTACK, MOVE_ATTACK, sess.blades[p1], sess.blades[p2], base_eff, effective_stats(sess, p2)
        )
        self.assertGreater(dmg_corr, dmg_norm * 1.8)

        # Defense counter power 2x (Shadow Crux Overdrive)
        _, ctr_norm, _, _ = sess_base.attack_manager.resolve_pair(
            p2, p1, MOVE_ATTACK, MOVE_DEFENSE, effective_stats(sess_base, p2), base_eff, effective_stats(sess_base, p2), base_eff
        )
        _, ctr_corr, _, _ = sess.attack_manager.resolve_pair(
            p2, p1, MOVE_ATTACK, MOVE_DEFENSE, effective_stats(sess, p2), base_eff, effective_stats(sess, p2), base_eff
        )
        self.assertAlmostEqual(ctr_corr, ctr_norm * 2.0, places=4)

        # Stage 2: Corruption Boost (+30% on top -> 1.95x total, no stacking, once per battle)
        ok2, _, _ = C.activate_stage2(sess, p1)
        self.assertTrue(ok2)
        self.assertFalse(C.activate_stage2(sess, p1)[0])
        s2_a = effective_stats(sess, p1)
        s2_b = effective_stats(sess, p1)
        self.assertEqual(s2_a, s2_b)
        for stat in ("attack", "defense", "stamina"):
            self.assertAlmostEqual(s2_a[stat], base_eff[stat] * 1.5 * 1.3, places=4)

        # +400% (5x) special effect scaling: Counter Break 100% reflect -> 500% reflect
        sess.ability.apply(p1, p2, sess.blades[p1], sess.blades[p2], MOVE_SPECIAL, "win", 100, 0, is_first_hit=True, is_last_hit=True)
        _, reflected, def_logs = sess.ability.apply(p2, p1, sess.blades[p2], sess.blades[p1], MOVE_ATTACK, "win", 40, 0)
        self.assertEqual(reflected, 200)  # 40 * 500% = 200
        self.assertTrue(any("Abyssal Counter Break" in l for l in def_logs))

        # Round summary displays corrupted move names
        summary = "\n".join(
            sess.attack_manager.build_round_summary(
                sess.players[0], sess.players[1], p1, p2, MOVE_ATTACK, MOVE_SPECIAL, 50, 100, "win", "win", []
            )
        )
        self.assertIn("Crimson Eclipse Launch", summary)

    def test_turn_timers_special_drain_and_auto_cleanup(self):
        A.grant_corruption_access(self.granted_id)
        p1 = str(self.granted_id)
        p2 = "999002"
        sess = _DummySession(p1, _storm_spriggan(), p2)
        base_eff = effective_stats(sess, p1)
        C.state_for(sess, p1)["unlocked"] = True
        C.activate_stage1(sess, p1)
        C.activate_stage2(sess, p1)

        st = C.state_for(sess, p1)
        self.assertEqual(st["corruption_turns_remaining"], 20)
        self.assertEqual(st["boost_turns_remaining"], 5)

        # 4 end_of_turn ticks -> boost at 1, corruption at 16
        for _ in range(4):
            C.end_of_turn(sess, p1)
        self.assertTrue(st["corruption_boost_active"])
        self.assertEqual(st["boost_turns_remaining"], 1)
        self.assertEqual(st["corruption_turns_remaining"], 16)

        # 5th tick -> boost expires and strips Stage 2 modifiers immediately
        logs, embeds = C.end_of_turn(sess, p1)
        self.assertFalse(st["corruption_boost_active"])
        self.assertEqual(st["boost_turns_remaining"], 0)
        self.assertEqual(st["corruption_turns_remaining"], 15)
        self.assertTrue(embeds)
        for stat in ("attack", "defense", "stamina"):
            self.assertAlmostEqual(effective_stats(sess, p1)[stat], base_eff[stat] * 1.5, places=4)

        # Special move immediately drains 10 turns (15 -> 5)
        sp_logs, sp_embeds = C.on_special_executed(sess, p1)
        self.assertEqual(st["corruption_turns_remaining"], 5)
        self.assertTrue(sp_logs and sp_embeds)
        self.assertTrue(st["is_corrupted"])

        # Second Special move drains remaining 5 -> 0 and immediately reverts to Storm Spriggan
        sp_logs2, sp_embeds2 = C.on_special_executed(sess, p1)
        self.assertFalse(st["is_corrupted"])
        self.assertEqual(st["corruption_turns_remaining"], 0)
        self.assertEqual(sess.blades[p1]["name"], "Storm Spriggan")
        self.assertEqual(sess.blades[p1]["special_move"]["name"], "Counter Break")
        self.assertEqual(effective_stats(sess, p1), base_eff)
        self.assertEqual(REGISTRY.find_bey("Storm Spriggan")["name"], "Storm Spriggan")

        # Stability == 0 auto-cleanup strips Stage 2 & Stage 1 immediately
        sess2 = _DummySession(p1, _storm_spriggan(), p2)
        C.state_for(sess2, p1)["unlocked"] = True
        C.activate_stage1(sess2, p1)
        C.activate_stage2(sess2, p1)
        C.cleanup_on_ringout(sess2, p1)
        st2 = C.state_for(sess2, p1)
        self.assertFalse(st2["corruption_boost_active"])
        self.assertFalse(st2["is_corrupted"])
        self.assertEqual(sess2.blades[p1]["name"], "Storm Spriggan")

    def test_battle_ui_button_visibility_and_stealth_click(self):
        from cogs.battle.session import _InChannelControlPanel

        A.grant_corruption_access(self.granted_id)
        p1 = str(self.granted_id)
        p2 = str(self.ungranted_id)
        sess = _DummySession(p1, _storm_spriggan(), p2)
        sess.channel = MagicMock()
        sess.channel.send = AsyncMock()
        sess.panel_msg = None
        sess.story_match = None
        sess.avatars_enabled = False
        sess.skills_manager = None
        sess.original_generation = None
        sess.is_player = lambda u: str(getattr(u, "id", "")) in (p1, p2)
        sess._battle_card_file = AsyncMock(return_value=None)
        sess._resolve_lock = asyncio.Lock()

        async def _run():
            # Locked initially -> Corruption button removed
            panel0 = _InChannelControlPanel(sess)
            self.assertNotIn(panel0.btn_corruption, panel0.children)

            # Unlocked -> Stage 1 button visible
            C.state_for(sess, p1)["unlocked"] = True
            panel1 = _InChannelControlPanel(sess)
            sess._current_view = panel1
            self.assertIn(panel1.btn_corruption, panel1.children)
            self.assertIn("Storm Spriggan CS", panel1.btn_corruption.label)

            # Non-granted player clicks -> silent defer(), zero response message, state unchanged
            intr_bad = SimpleNamespace(
                user=SimpleNamespace(id=int(p2)),
                response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
                followup=SimpleNamespace(send=AsyncMock()),
            )
            await panel1.btn_corruption.callback(intr_bad)
            intr_bad.response.defer.assert_awaited_once()
            intr_bad.response.send_message.assert_not_called()
            intr_bad.followup.send.assert_not_called()
            self.assertFalse(C.is_corrupted(sess, p1))

            # Granted player clicks -> Stage 1 activates + dramatic embed sent + Stage 2 button next
            intr_ok = SimpleNamespace(
                user=SimpleNamespace(id=int(p1)),
                response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
                followup=SimpleNamespace(send=AsyncMock()),
            )
            await panel1.btn_corruption.callback(intr_ok)
            intr_ok.response.defer.assert_awaited_once()
            intr_ok.followup.send.assert_awaited_once()
            sess.channel.send.assert_awaited_once()
            self.assertTrue(C.is_corrupted(sess, p1))
            self.assertIsInstance(sess._current_view, _InChannelControlPanel)
            self.assertIn("Corruption Boost", sess._current_view.btn_corruption.label)

        asyncio.run(_run())

    def test_level_100_special_scaling_and_round_body_expiry_summary(self):
        from cogs.battle.session import BattleSession

        A.grant_corruption_access(self.granted_id)
        p1_id = str(self.granted_id)
        p2_id = str(self.ungranted_id)

        # Level-100 Special scaling bypasses SPECIAL_SCALE_CAP clamping
        sess_lv = _DummySession(p1_id, _storm_spriggan(), p2_id)
        sess_lv.special_stats[p1_id] = 164  # ~2x base 82 at Lv.100
        C.state_for(sess_lv, p1_id)["unlocked"] = True
        C.activate_stage1(sess_lv, p1_id)
        dmg_s1, _ = sess_lv.attack_manager._resolve_special(
            p1_id, p2_id, MOVE_SPECIAL, sess_lv.blades[p1_id], sess_lv.blades[p2_id], []
        )
        C.activate_stage2(sess_lv, p1_id)
        dmg_s2, _ = sess_lv.attack_manager._resolve_special(
            p1_id, p2_id, MOVE_SPECIAL, sess_lv.blades[p1_id], sess_lv.blades[p2_id], []
        )
        self.assertGreater(dmg_s2, dmg_s1)

        # End-to-end __resolve_round_body on the Special drain expiry turn
        p1 = SimpleNamespace(id=self.granted_id, display_name="Granted")
        p2 = SimpleNamespace(id=self.ungranted_id, display_name="Rival")
        prefetch = {
            p1_id: {"profile": {}, "part_deltas": {}, "effective_special": 82, "skill_commit": {}},
            p2_id: {"profile": {}, "part_deltas": {}, "effective_special": 82, "skill_commit": {}},
        }
        chan = MagicMock()
        chan.send = AsyncMock()
        bs = BattleSession(
            MagicMock(), chan, p1, p2, _storm_spriggan(), _dummy_opponent(),
            payout=False, avatars_enabled=False, _prefetch=prefetch,
        )
        C.state_for(bs, p1_id)["unlocked"] = True
        C.activate_stage1(bs, p1_id)
        C.state_for(bs, p1_id)["corruption_turns_remaining"] = 10
        bs.stamina_manager.gauge[p1_id] = 150
        bs.moves = {p1_id: MOVE_SPECIAL, p2_id: MOVE_ATTACK}
        bs._battle_card_file = AsyncMock(return_value=None)
        bs._prime_npc_move = AsyncMock()

        asyncio.run(bs._BattleSession__resolve_round_body())

        self.assertFalse(C.is_corrupted(bs, p1_id))
        self.assertEqual(bs.blades[p1_id]["name"], "Storm Spriggan")
        sent_embeds = [c.kwargs.get("embed") for c in chan.send.call_args_list if c.kwargs.get("embed")]
        summary_embed = sent_embeds[0]
        self.assertIn("Storm Spriggan CS", summary_embed.author.name)
        self.assertIn("Abyssal Counter Break", summary_embed.description)


if __name__ == "__main__":
    unittest.main()
