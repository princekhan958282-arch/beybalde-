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
        with patch("cogs.economy.profile.get_user", AsyncMock(return_value={})):
            asyncio.run(ProfileCog.beypedia.callback(prof_cog, ctx_granted, name="storm_spriggan_cs"))
        prof_cog._send_bey_card.assert_awaited_once()
        sent_blade = prof_cog._send_bey_card.call_args[0][1]
        self.assertEqual(sent_blade["name"], "Storm Spriggan CS")
        self.assertEqual(sent_blade["special_move"]["name"], "Abyssal Counter Break")
        self.assertEqual(REGISTRY.find_bey("Storm Spriggan")["name"], "Storm Spriggan")

        # CS+ must stay hidden until the authorized owner's actual awakening.
        from utils.corruption_progress import CS_PLUS_KEY
        prof_cog._send_bey_card.reset_mock()
        with patch("cogs.economy.profile.get_user", AsyncMock(return_value={})):
            asyncio.run(ProfileCog.beypedia.callback(prof_cog, ctx_granted, name="Storm Spriggan CS+"))
        prof_cog._send_bey_card.assert_not_called()
        with patch("cogs.economy.profile.get_user", AsyncMock(return_value={CS_PLUS_KEY: True})):
            asyncio.run(ProfileCog.beypedia.callback(prof_cog, ctx_ungranted, name="Storm Spriggan CS+"))
            prof_cog._send_bey_card.assert_not_called()
            asyncio.run(ProfileCog.beypedia.callback(prof_cog, ctx_granted, name="Storm Spriggan CS+"))
        plus_card = prof_cog._send_bey_card.call_args[0][1]
        self.assertEqual(plus_card["name"], C.CS_PLUS_NAME)
        self.assertEqual(plus_card["stats"]["attack"], round(_storm_spriggan()["stats"]["attack"] * 2.3))
        self.assertIn("no Corruption turn cost", plus_card["special_move"]["description"])
        self.assertIn("500%", plus_card["abilities"][1]["description"])
        self.assertIn("storm spriggan cs", IC._art_aliases(C.CS_PLUS_NAME))

        # Revoke works cleanly
        res_rev = asyncio.run(
            A.run("corruption_revoke", A.ActionCtx(invoker_id=self.owner_id, target_id=self.granted_id))
        )
        self.assertTrue(res_rev.ok)
        self.assertFalse(A.has_corruption_access(self.granted_id))

    def test_single_bey_scope_and_one_hit_unlock_once_per_battle(self):
        A.grant_corruption_access(self.granted_id)
        # Storm Spriggan X does not qualify
        sx = copy.deepcopy(REGISTRY.find_bey("Storm Spriggan X"))
        sess_x = _DummySession(str(self.granted_id), sx)
        self.assertIsNone(C.state_for(sess_x, str(self.granted_id)))

        # Ungranted Storm Spriggan does not qualify
        sess_no = _DummySession(str(self.ungranted_id), _storm_spriggan())
        self.assertIsNone(C.state_for(sess_no, str(self.ungranted_id)))

        # Granted Storm Spriggan unlocks after the first qualifying battle hit
        p1 = str(self.granted_id)
        p2 = "999002"
        sess = _DummySession(p1, _storm_spriggan(), p2)
        logs: list[str] = []
        C.record_round_hits(sess, p1, p2, MOVE_ATTACK, MOVE_DEFENSE, {p1: 20, p2: 0}, 0, 0, logs)
        self.assertEqual(C.state_for(sess, p1)["hits_count"], 1)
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

        # Repeated effective_stats ticks never compound Stage 1 (+100%)
        s1_a = effective_stats(sess, p1)
        s1_b = effective_stats(sess, p1)
        self.assertEqual(s1_a, s1_b)
        for stat in ("attack", "defense", "stamina"):
            self.assertAlmostEqual(s1_a[stat], base_eff[stat] * 2.0, places=4)

        # Normal Spriggan Layer heal is suppressed while corrupted
        _, _, win_logs = sess.ability.apply(p1, p2, sess.blades[p1], sess.blades[p2], MOVE_ATTACK, "win", 50, 0)
        self.assertFalse(any("Spriggan Layer" in l for l in win_logs))

        # Corrupted moveset 4x power: Crimson Eclipse Launch (Attack) & Shadow Crux Overdrive (Defense counter)
        sess_base = _DummySession(p1, _storm_spriggan(), p2)
        dmg_norm, _, _, _ = sess_base.attack_manager.resolve_pair(
            p1, p2, MOVE_ATTACK, MOVE_ATTACK, sess_base.blades[p1], sess_base.blades[p2], base_eff, effective_stats(sess_base, p2)
        )
        # Compare Attack power with same effective stats to isolate 4x move strength
        dmg_corr, _, _, _ = sess.attack_manager.resolve_pair(
            p1, p2, MOVE_ATTACK, MOVE_ATTACK, sess.blades[p1], sess.blades[p2], base_eff, effective_stats(sess, p2)
        )
        # Move power is scaled inside the Pokémon-style formula, not the
        # additive +2 damage term. This assertion was already failing on main.
        self.assertAlmostEqual(dmg_corr, (dmg_norm - 2) * 4.0 + 2, places=4)

        # Defense counter power 2x (Shadow Crux Overdrive)
        _, ctr_norm, _, _ = sess_base.attack_manager.resolve_pair(
            p2, p1, MOVE_ATTACK, MOVE_DEFENSE, effective_stats(sess_base, p2), base_eff, effective_stats(sess_base, p2), base_eff
        )
        _, ctr_corr, _, _ = sess.attack_manager.resolve_pair(
            p2, p1, MOVE_ATTACK, MOVE_DEFENSE, effective_stats(sess, p2), base_eff, effective_stats(sess, p2), base_eff
        )
        self.assertAlmostEqual(ctr_corr, ctr_norm * 4.0, places=4)

        # Stage 2: Corruption Boost (+70% on top -> 3.4x total, no stacking, once per battle)
        ok2, _, _ = C.activate_stage2(sess, p1)
        self.assertTrue(ok2)
        self.assertFalse(C.activate_stage2(sess, p1)[0])
        s2_a = effective_stats(sess, p1)
        s2_b = effective_stats(sess, p1)
        self.assertEqual(s2_a, s2_b)
        for stat in ("attack", "defense", "stamina"):
            self.assertAlmostEqual(s2_a[stat], base_eff[stat] * 2.0 * 1.7, places=4)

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

    def test_cs_plus_preserves_special_reflection_and_scope(self):
        from utils.corruption_progress import CS_PLUS_KEY
        A.grant_corruption_access(self.granted_id)
        p1, p2 = str(self.granted_id), "999002"
        sess = _DummySession(p1, _storm_spriggan(), p2)
        sess._prefetch = {p1: {"profile": {CS_PLUS_KEY: True}}}
        C.init_session(sess)
        C.state_for(sess, p1)["unlocked"] = True
        C.activate_stage1(sess, p1)
        C.activate_stage2(sess, p1)
        C.activate_stage2(sess, p1)
        self.assertFalse(C.activate_stage2(sess, p1)[0])
        sess.ability.apply(p1, p2, sess.blades[p1], sess.blades[p2], MOVE_SPECIAL, "win", 100, 0,
                           is_first_hit=True, is_last_hit=True)
        _, reflected, _ = sess.ability.apply(p2, p1, sess.blades[p2], sess.blades[p1], MOVE_ATTACK, "win", 40, 0)
        self.assertEqual(reflected, 200)  # 40 incoming damage × 500% evolved Counter Break
        sess.ability.apply(p1, p2, sess.blades[p1], sess.blades[p2], MOVE_SPECIAL, "win", 100, 0,
                           is_first_hit=True, is_last_hit=True)
        _, reflected_crit, crit_logs = sess.ability.apply(
            p2, p1, sess.blades[p2], sess.blades[p1], MOVE_ATTACK, "win", 80, 0
        )  # already-critical 80 damage yields a 400-point Counter Break reflection
        self.assertGreaterEqual(reflected_crit, 400)  # the attacker can add other return damage
        self.assertTrue(any("reflected 400 damage" in line for line in crit_logs))
        C.cleanup_on_ringout(sess, p1)
        self.assertFalse(C.is_corrupted(sess, p1))
        self.assertEqual(C.stat_multiplier(sess, p1), 1)
        # An entitlement without the legacy grant must not create CS+.
        A.revoke_corruption_access(self.granted_id)
        C.init_session(sess)
        self.assertIsNone(C.state_for(sess, p1))

    def test_instability_turn_and_auto_cleanup(self):
        A.grant_corruption_access(self.granted_id)
        p1 = str(self.granted_id)
        p2 = "999002"
        sess = _DummySession(p1, _storm_spriggan(), p2)
        base_eff = effective_stats(sess, p1)
        st = C.state_for(sess, p1)
        st["unlocked"] = True
        C.activate_stage1(sess, p1)
        C.activate_stage2(sess, p1)
        self.assertEqual(st["corruption_turns_remaining"], 1)
        self.assertEqual(st["boost_turns_remaining"], 1)
        # Special cannot skip the completed-round requirement.
        self.assertEqual(C.on_special_executed(sess, p1), ([], []))
        self.assertTrue(st["is_corrupted"])
        for i in range(4):
            logs, embeds = C.end_of_turn(sess, p1)
            self.assertEqual(st["completed_cycles"], i + 1)
            self.assertIn(C.INSTABILITY_HINTS[i], embeds[0].description)
            self.assertFalse(st["is_corrupted"])
            self.assertFalse(st["corruption_boost_active"])
            self.assertEqual(sess.blades[p1]["name"], "Storm Spriggan")
            self.assertEqual(sess.blades[p1]["special_move"]["name"], "Counter Break")
            self.assertEqual(effective_stats(sess, p1), base_eff)
            self.assertTrue(C.can_activate_stage1(sess, p1))
            if i < 3:
                self.assertTrue(C.activate_stage1(sess, p1)[0])
                self.assertFalse(C.activate_stage1(sess, p1)[0])
        # The irreversible upgrade must use the persistent live path.
        self.assertFalse(C.activate_stage1(sess, p1)[0])
        sess2 = _DummySession(p1, _storm_spriggan(), p2)
        C.state_for(sess2, p1)["unlocked"] = True
        C.activate_stage1(sess2, p1)
        C.activate_stage2(sess2, p1)
        C.cleanup_on_ringout(sess2, p1)
        st2 = C.state_for(sess2, p1)
        self.assertFalse(st2["corruption_boost_active"])
        self.assertFalse(st2["is_corrupted"])
        self.assertEqual(st2["completed_cycles"], 0)

    def test_battle_ui_button_visibility_and_stealth_click(self):
        from cogs.battle.session import _InChannelControlPanel, BattleSession

        A.grant_corruption_access(self.granted_id)
        p1 = str(self.granted_id)
        p2 = str(self.ungranted_id)
        sess = _DummySession(p1, _storm_spriggan(), p2)
        sess.channel = MagicMock()
        sess.channel.send = AsyncMock()
        sess.panel_msg = SimpleNamespace(edit=AsyncMock())
        sess._send_battle_notice = BattleSession._send_battle_notice.__get__(sess)
        sess._status_embed = lambda: None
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
        C.state_for(bs, p1_id)["corruption_turns_remaining"] = 11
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
