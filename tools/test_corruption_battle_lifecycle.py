"""Real BattleSession regressions for the silent Storm Spriggan CS failure."""
import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from cogs.battle import corruption as C
from cogs.battle.session import BattleSession, _InChannelControlPanel
from cogs.core.constants import MOVE_ATTACK, MOVE_CHARGE, MOVE_DEFENSE, MOVE_SPECIAL, MOVE_STAMINA
from utils import corruption_progress as P, database as DB
from utils.userstore import UserStore


def interaction(player):
    return SimpleNamespace(user=player,
                           response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
                           followup=SimpleNamespace(send=AsyncMock()))


class CorruptionBattleLifecycle(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = UserStore(str(Path(self.tmp.name) / "test.db"))
        self.store.ensure_ready()
        self.patchers = [
            patch.object(DB, "USER_STORE", self.store),
            patch.object(C, "has_corruption_access", lambda key: str(key) == "55"),
        ]
        for p in self.patchers:
            p.start()
        self.players = [
            SimpleNamespace(id=55, display_name="Spriggan", mention="<@55>", bot=False),
            SimpleNamespace(id=56, display_name="Rival", mention="<@56>", bot=False),
        ]
        for player, name in zip(self.players, ("Storm Spriggan", "Victory Valkyrie")):
            p = DB._default_profile(str(player.id))
            p.update(inventory=[name], active_beyblade=name)
            self.store.put_one(str(player.id), p)
        self.msg = SimpleNamespace(edit=AsyncMock())
        self.channel = SimpleNamespace(send=AsyncMock(return_value=self.msg), guild=None)
        self.session = await BattleSession.create(
            bot=SimpleNamespace(dispatch=lambda *a: None), channel=self.channel,
            p1=self.players[0], p2=self.players[1],
            blade1=DB.get_beyblade("Storm Spriggan"),
            blade2=DB.get_beyblade("Victory Valkyrie"), avatars_enabled=False)
        self.session._battle_card_file = AsyncMock(return_value=None)
        self.session.panel_msg = self.msg
        self.session._current_view = _InChannelControlPanel(self.session)
        self.session.moves = {"55": MOVE_ATTACK, "56": MOVE_DEFENSE}
        await self.session._resolve_round()
        self.assertEqual(self.session.round, 2)
        self.assertTrue(C.can_activate_stage1(self.session, "55"))

    async def asyncTearDown(self):
        if self.session._current_view:
            self.session._current_view.stop()
        for p in reversed(self.patchers):
            p.stop()
        self.store.close()
        self.tmp.cleanup()

    def result_embeds(self):
        return [c.kwargs["embed"] for c in self.channel.send.call_args_list if c.kwargs.get("embed")]

    async def test_move_callbacks_while_corruption_panel_is_editing_resolve_once(self):
        s = self.session
        old = s._current_view
        entered, release = asyncio.Event(), asyncio.Event()

        async def edit(**kwargs):
            entered.set()
            await release.wait()

        self.msg.edit.side_effect = edit
        activation = asyncio.create_task(old.btn_corruption.callback(interaction(self.players[0])))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            self.assertTrue(s._resolve_lock.locked())
            self.assertIs(s._current_view, old)
            self.assertFalse(old.is_finished())
            # Both players use the actual old control panel while the CS image
            # is being uploaded. Previously the scheduled resolution returned
            # early and did not resume until timeout (or never).
            await old.btn_charge.callback(interaction(self.players[0]))
            await old.btn_charge.callback(interaction(self.players[1]))
            await asyncio.sleep(0)
            self.assertEqual(s.round, 2)
        finally:
            release.set()
            await activation
        for _ in range(100):
            if s.round == 3 and not s._resolve_lock.locked():
                break
            await asyncio.sleep(.01)
        self.assertEqual(s.round, 3)
        self.assertFalse(s.finished, (s.round, s.hp, s.stamina_manager.stamina, s.technical_abort))
        self.assertFalse(C.is_corrupted(s, "55"))
        self.assertEqual(s.moves, {"55": None, "56": None})
        self.assertEqual(C.state_for(s, "55")["completed_cycles"], 1)
        self.assertTrue(C.can_activate_stage1(s, "55"))
        # Late duplicate requests and timeouts of replaced views cannot
        # resolve/forfeit the next round.
        await s._resolve_round(expected_round=2)
        await old.on_timeout()
        self.assertEqual(s.round, 3)
        self.assertFalse(s.finished, (s.round, s.hp, s.stamina_manager.stamina, s.technical_abort))

    async def test_failed_corruption_edit_posts_replacement_and_boost_still_works(self):
        s = self.session
        old = s._current_view
        self.msg.edit.side_effect = RuntimeError("attachment edit failed")
        await old.btn_corruption.callback(interaction(self.players[0]))
        current = s._current_view
        self.assertIsNot(current, old)
        self.assertTrue(old.is_finished())
        self.assertIn("Corruption Boost", current.btn_corruption.label)
        self.assertIs(self.channel.send.call_args.kwargs["view"], current)
        self.msg.edit.side_effect = None
        await current.btn_corruption.callback(interaction(self.players[0]))
        self.assertTrue(C.is_boost_active(s, "55"))
        self.assertEqual(C.state_for(s, "55")["boost_turns_remaining"], 1)

    async def test_failed_edit_and_fallback_keep_original_controls(self):
        s = self.session
        old = s._current_view
        self.msg.edit.side_effect = RuntimeError("edit failed")
        self.channel.send.side_effect = RuntimeError("send failed")
        try:
            await old.btn_corruption.callback(interaction(self.players[0]))
        finally:
            self.channel.send.side_effect = None
            self.msg.edit.side_effect = None
        self.assertIs(s._current_view, old)
        self.assertFalse(old.is_finished())
        self.assertTrue(C.is_corrupted(s, "55"))
        await old.btn_corruption.callback(interaction(self.players[0]))
        self.assertTrue(C.is_boost_active(s, "55"))

    async def test_actual_knockout_pays_fresh_profile_and_announces_once(self):
        s = self.session
        await s._current_view.btn_corruption.callback(interaction(self.players[0]))
        await s._current_view.btn_corruption.callback(interaction(self.players[0]))
        # A real inventory revision/coin change during combat used to reject
        # the frozen profile and leave both completion events set with no win.
        def concurrent_upgrade(profile):
            profile[P.REVISION] = int(profile.get(P.REVISION, 0)) + 1
            profile["coins"] = int(profile.get("coins", 0)) + 12345
        await DB.mutate_user(55, concurrent_upgrade)
        rev = (await DB.get_user(55))[P.REVISION]
        # A lethal boosted move goes through normal combat, not a mocked result.
        s.hp["56"] = 1
        s.stamina_manager.gauge["55"] = 150
        s.moves = {"55": MOVE_SPECIAL, "56": MOVE_CHARGE}
        await s._resolve_round()
        self.assertTrue(s.finished and s.corruption_settled.is_set() and s._done_event.is_set())
        self.assertEqual(s.winner_id, 55)
        w = await DB.get_user(55)
        self.assertEqual(w["wins"], 1)
        self.assertGreater(w["coins"], 12345)
        self.assertEqual(w[P.REVISION], rev)
        self.assertEqual((await DB.get_user(56))["losses"], 1)
        self.assertTrue(any("WINS!" in (e.title or "") for e in self.result_embeds()))
        self.assertFalse(any(e.title == "🌑 Unknown" for e in self.result_embeds()))
        self.assertFalse(any("Battle Error" in str(c) for c in self.channel.send.call_args_list))
        await s._end_battle()
        self.assertEqual((await DB.get_user(55))["wins"], 1)

    async def test_live_cs_plus_awakening_and_persistent_boost(self):
        from cogs.battle.purification import effective_stats
        s = self.session
        stale = await DB.get_user(55)
        st = C.state_for(s, "55")
        for idx in range(4):
            panel = s._current_view
            await panel.btn_corruption.callback(interaction(self.players[0]))
            self.assertTrue(C.is_corrupted(s, "55"))
            self.assertEqual(s.blades["55"]["name"], C.CORRUPTED_NAME)
            self.assertAlmostEqual(C.stat_multiplier(s, "55"), 2.0)
            # A stale button cannot count as another activation.
            await panel.btn_corruption.callback(interaction(self.players[0]))
            self.assertFalse(C.can_activate_stage1(s, "55"))
            move = MOVE_STAMINA if idx % 2 == 0 else MOVE_CHARGE
            s.moves = {"55": move, "56": move}
            await s._resolve_round()
            self.assertFalse(s.finished, (s.round, s.hp, s.stamina_manager.stamina, s.technical_abort))
            self.assertFalse(C.is_corrupted(s, "55"))
            self.assertTrue(C.can_activate_stage1(s, "55"))
            self.assertEqual(st["completed_cycles"], idx + 1)
            self.assertFalse((await DB.get_user(55)).get(P.CS_PLUS_KEY))
            self.assertTrue(any(C.INSTABILITY_HINTS[idx] in (e.description or "")
                                for e in self.result_embeds()))

        base_stats = effective_stats(s, "55")
        # If the database fails, no upgrade/UI side effect; retry works.
        with patch.object(DB, "mutate_user", AsyncMock(side_effect=RuntimeError("db unavailable"))):
            await s._current_view.btn_corruption.callback(interaction(self.players[0]))
        self.assertFalse(st["cs_plus"])
        self.assertTrue(C.can_activate_stage1(s, "55"))
        self.assertFalse(s.finished, (s.round, s.hp, s.stamina_manager.stamina, s.technical_abort))

        await s._current_view.btn_corruption.callback(interaction(self.players[0]))
        self.assertTrue(st["cs_plus"])
        self.assertEqual(s.blades["55"]["name"], C.CS_PLUS_NAME)
        self.assertTrue((await DB.get_user(55))[P.CS_PLUS_KEY])
        self.assertEqual(sum("CS+ UNLOCKED" in (e.title or "") for e in self.result_embeds()), 1)
        # A stale whole-profile writer cannot erase the awakening.
        await DB.update_user(55, stale)
        self.assertTrue((await DB.get_user(55))[P.CS_PLUS_KEY])
        self.assertAlmostEqual(C.stat_multiplier(s, "55"), 2.3)
        self.assertAlmostEqual(C.move_multiplier(s, "55"), 4)
        for stacks in (1, 2):
            await s._current_view.btn_corruption.callback(interaction(self.players[0]))
            self.assertEqual(st["boost_stacks"], stacks)
            expected = 2.3 * (1 + .7 * stacks)
            self.assertAlmostEqual(C.stat_multiplier(s, "55"), expected)
            self.assertAlmostEqual(C.special_damage_multiplier(s, "55"), expected)
            self.assertEqual(C.special_effect_multiplier(s, "55"), 5)
            first = effective_stats(s, "55")
            self.assertEqual(first, effective_stats(s, "55"))
            for stat in ("attack", "defense", "stamina"):
                self.assertAlmostEqual(first[stat], base_stats[stat] * expected, places=4)
        self.assertFalse(C.can_activate_stage2(s, "55"))
        self.assertNotIn(s._current_view.btn_corruption, s._current_view.children)
        for _ in range(30):
            self.assertEqual(C.on_special_executed(s, "55"), ([], []))
            self.assertEqual(C.end_of_turn(s, "55"), ([], []))
        self.assertTrue(C.is_corrupted(s, "55"))
        self.assertEqual(st["boost_stacks"], 2)
        self.assertIsNone(st["corruption_turns_remaining"])
        self.assertIsNone(st["boost_turns_remaining"])
        # Actual boosted Special, normal battle completion and settlement.
        s.hp["56"] = 1
        s.stamina_manager.gauge["55"] = 150
        s.moves = {"55": MOVE_SPECIAL, "56": MOVE_CHARGE}
        await s._resolve_round()
        self.assertTrue(s.finished and s._done_event.is_set() and not s.technical_abort)
        self.assertEqual(s.winner_id, 55)
        self.assertTrue((await DB.get_user(55))[P.CS_PLUS_KEY])
        self.assertEqual((await DB.get_user(55))["wins"], 1)
        result_embeds = self.result_embeds()
        self.assertIn("WINS!", result_embeds[-2].title)
        self.assertEqual(result_embeds[-1].title, "🌑 Unknown")
        self.assertIn("I will return for you.", result_embeds[-1].description)
        await s._end_battle()
        self.assertEqual(sum(e.title == "🌑 Unknown" for e in self.result_embeds()), 1)

        # Re-open the SQLite database and start another real battle.
        self.store.close()
        with patch.object(DB, "USER_STORE", UserStore(str(Path(self.tmp.name) / "test.db"))) as reopened:
            reopened.ensure_ready()
            try:
                next_battle = await BattleSession.create(
                    bot=SimpleNamespace(dispatch=lambda *a: None), channel=self.channel,
                    p1=self.players[0], p2=self.players[1],
                    blade1=DB.get_beyblade("Storm Spriggan"),
                    blade2=DB.get_beyblade("Victory Valkyrie"), avatars_enabled=False)
                next_state = C.state_for(next_battle, "55")
                self.assertTrue(next_state["cs_plus"])
                self.assertEqual(next_state["boost_stacks"], 0)
                next_state["unlocked"] = True
                ok, _, embed = await C.activate_stage1_live(next_battle, "55")
                self.assertTrue(ok)
                self.assertNotIn("UNLOCKED", embed.title)
                self.assertEqual(next_battle.blades["55"]["name"], C.CS_PLUS_NAME)
                self.assertIsNone(C.state_for(next_battle, "56"))
                next_battle.hp["56"] = 0
                await next_battle._end_battle()
                self.assertEqual(sum(e.title == "🌑 Unknown" for e in self.result_embeds()), 1)
            finally:
                reopened.close()

    async def test_completion_waits_until_result_delivery(self):
        s = self.session
        arrived, release = asyncio.Event(), asyncio.Event()

        async def send(*args, **kwargs):
            embed = kwargs.get("embed")
            if embed and "WINS!" in (embed.title or ""):
                arrived.set()
                await release.wait()
            return self.msg

        self.channel.send.side_effect = send
        s.hp["56"] = 0
        task = asyncio.create_task(s._end_battle())
        try:
            await asyncio.wait_for(arrived.wait(), 1)
            self.assertEqual(s.winner_id, 55)
            self.assertFalse(s._done_event.is_set())
            self.assertFalse(s.corruption_settled.is_set())
        finally:
            release.set()
            await task
        self.assertTrue(s._done_event.is_set() and s.corruption_settled.is_set())

    async def test_result_panel_edit_failure_does_not_stop_payout(self):
        s = self.session
        self.msg.edit.side_effect = RuntimeError("Discord edit refused")
        s.hp["56"] = 0
        await s._end_battle()
        self.assertEqual((await DB.get_user(55))["wins"], 1)
        self.assertTrue(any("WINS!" in (e.title or "") for e in self.result_embeds()))

    async def test_unexpected_round_error_reports_technical_abort_without_payout(self):
        s = self.session
        s.moves = {"55": MOVE_ATTACK, "56": MOVE_ATTACK}
        with patch.object(s, "_BattleSession__resolve_round_body", AsyncMock(side_effect=RuntimeError("injected"))):
            await s._resolve_round()
        self.assertTrue(s.finished and s.technical_abort and s._done_event.is_set())
        self.assertIsNone(s.winner_id)
        self.assertEqual((await DB.get_user(55))["wins"], 0)
        self.assertEqual((await DB.get_user(56))["losses"], 0)
        self.assertTrue(any("Battle Error" in str(c) for c in self.channel.send.call_args_list))


if __name__ == "__main__":
    unittest.main()
