"""Regression checks for costly hot paths: real SQLite store and Discord seams."""
import asyncio
import tempfile
from pathlib import Path
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from tools.benchmark_system_hotpaths import CountingStore
from tools import sim_story as H
from utils import database as DB
from utils.bey_components import reconcile
from utils.render_workers import render_card, render_battle_card
from cogs.ui.inventory_ui import InventoryView
from cogs.core import onboarding
from cogs.economy.chat_xp import ChatXPCog
from cogs.battle.session import BattleSession
from utils import trainer_levels as TL


class HotpathTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = CountingStore(str(Path(self.tmp.name)/"users.db"), 0)
        self.patch = patch.object(DB, "USER_STORE", self.store)
        self.patch.start()
        for uid, blade in ((101,"Victory Valkyrie"),(102,"Storm Spriggan")):
            p=DB._default_profile(str(uid))
            p.update(inventory=[blade]*500,active_beyblade=blade,coins=100)
            reconcile(p)
            self.store.put_one(str(uid),p)
            await DB.get_user(uid)
        self.store.reset()

    async def asyncTearDown(self):
        self.patch.stop()
        self.store.close()
        self.tmp.cleanup()

    async def test_warm_read_has_no_write_transaction_and_detached_result(self):
        p = await DB.get_user(101)
        self.assertEqual(self.store.calls, {"get_one": 1})
        p["coins"] = 999
        self.assertEqual((await DB.get_user(101))["coins"],100)
        self.assertFalse(self.store.main_thread_io)

    async def test_new_and_legacy_profiles_still_migrate_and_persist(self):
        self.store.put_one("199", {"inventory":["Victory Valkyrie"], "xp":500})
        p=await DB.get_user(199)
        self.assertEqual(p["level"], TL.level_from_xp(500))
        self.assertEqual(len(p["bey_instances"]),1)
        self.assertEqual(self.store.get_one("199"),p)
        empty=await DB.get_user(198)
        self.assertEqual(self.store.get_one("198"),empty)

    async def test_inventory_single_read_and_same_physical_copy_ids(self):
        view=await InventoryView.create(H.FakePlayer(101,"A"),H.FakePlayer(101,"A"))
        self.assertEqual(self.store.calls, {"get_one":1})
        self.assertFalse(self.store.main_thread_io)
        self.assertEqual(view._cache["bey"][0]["count"],500)
        self.assertEqual(len(view._bey_copies),500)
        self.assertEqual(len(view._bey_part_records),1000)
        view.stop()

    async def test_normal_session_reads_once_per_player(self):
        session=await BattleSession.create(None,H.FakeChannel(),H.FakePlayer(101,"A"),
                H.FakePlayer(102,"B"),H.get_beyblade("Victory Valkyrie"),
                H.get_beyblade("Storm Spriggan"),payout=False)
        self.assertEqual(self.store.calls, {"get_one":2})
        self.assertFalse(self.store.main_thread_io)
        self.assertGreater(session.hp["101"],0)
        self.assertEqual(session.bey_levels["101"],1)

    async def test_gate_single_raw_read_not_migrating_or_creating(self):
        bot=SimpleNamespace(is_owner=AsyncMock(return_value=False))
        self.assertTrue(await onboarding.has_started_id(bot,SimpleNamespace(id=101)))
        self.assertEqual(self.store.calls,{"get_one":1})
        self.assertFalse(self.store.main_thread_io)
        self.assertFalse(await onboarding.has_started_id(bot,SimpleNamespace(id=404)))
        self.assertFalse(self.store.has("404"))

    async def test_chat_two_rewards_one_transaction_no_gateway_io(self):
        before=await DB.get_user(101)
        self.store.reset()
        with patch("cogs.economy.chat_xp.random.randint",return_value=50):
            await ChatXPCog(None)._award(SimpleNamespace(author=H.FakePlayer(101,"A"),channel=H.FakeChannel()),101)
        self.assertEqual(self.store.calls,{"get_one":1,"put_one":1,"mutate_one":1})
        self.assertFalse(self.store.main_thread_io)
        after=await DB.get_user(101)
        self.assertEqual(after["xp"],before["xp"]+50)
        self.assertEqual(after["coins"],before["coins"]+TL.level_up_payout(0,TL.level_from_xp(50)))
        self.assertEqual(after["bey_progress"]["Victory Valkyrie"]["xp"],50)
        self.assertEqual(after["bey_instances"],before["bey_instances"])

    async def test_renderer_saturation_cannot_queue_db_or_battle(self):
        release=threading.Event()
        started=0
        lock=threading.Lock()
        def slow():
            nonlocal started
            with lock:
                started+=1
            release.wait(3)
            return threading.current_thread().name
        tasks=[asyncio.create_task(render_card(slow)) for _ in range(3)]
        try:
            for _ in range(200):
                if started==3:break
                await asyncio.sleep(.005)
            self.assertEqual(started,3)
            profile=await asyncio.wait_for(DB.get_user(101),1)
            self.assertEqual(profile["coins"],100)
            name=await asyncio.wait_for(render_battle_card(lambda: threading.current_thread().name),1)
            self.assertTrue(name.startswith("bey-battle-card"))
        finally:
            release.set()
            await asyncio.gather(*tasks)

    async def test_cold_community_config_coalesces_without_gateway_io(self):
        from cogs.community import config as C
        main = threading.get_ident()
        threads=[]
        def read(key):
            threads.append(threading.get_ident())
            return '"123"'
        C.invalidate()
        try:
            with patch.object(C.S, "config_get", side_effect=read):
                values=await asyncio.gather(*(C.get_async(C.K_MAIN_GUILD) for _ in range(12)))
                self.assertEqual(values,["123"]*12)
                self.assertEqual(len(threads),1)
                self.assertNotEqual(threads[0],main)
        finally:
            C.invalidate()
