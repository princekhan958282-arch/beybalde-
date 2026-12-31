"""Synthetic local baseline for inventory, battle setup and event-loop blocking.

Uses real SQLite-backed profiles, Discord view factory and BattleSession.
Inject an optional fixed per-store-operation delay to model a remote database;
not a measurement of production MySQL or Discord network latency.
"""
import asyncio
import argparse
from collections import Counter
import json
from pathlib import Path
from statistics import median
import tempfile
import threading
import time
from types import SimpleNamespace

from tools import sim_story as H
from utils import database as DB
from utils.bey_components import reconcile
from utils.userstore import UserStore
from cogs.economy.chat_xp import ChatXPCog
from cogs.ui.inventory_ui import InventoryView
from cogs.battle.session import BattleSession

class CountingStore(UserStore):
    def __init__(self, db_path, delay):
        super().__init__(db_path)
        self.delay = delay
        self.calls = Counter()
        self.main_thread_io = Counter()
        self.main_thread = threading.get_ident()
    def record(self, key):
        self.calls[key] += 1
        if threading.get_ident() == self.main_thread:
            self.main_thread_io[key] += 1
        if self.delay:
            time.sleep(self.delay)
    def get_one(self, uid):
        self.record("get_one")
        return super().get_one(uid)
    def mutate_one(self, uid, fn, touch=True):
        self.record("mutate_one")
        return super().mutate_one(uid, fn, touch=touch)
    def put_one(self, uid, profile, touch=True):
        self.record("put_one")
        return super().put_one(uid, profile, touch=touch)
    def has(self, uid):
        self.record("has")
        return super().has(uid)
    def reset(self):
        self.calls.clear()
        self.main_thread_io.clear()

async def measure(store, fn, repeats=3):
    durations, stalls = [], []
    calls, main = None, None
    for _ in range(repeats):
        store.reset()
        alive = True
        delays = []
        async def ticker():
            prev = time.perf_counter()
            while alive:
                await asyncio.sleep(.005)
                now = time.perf_counter()
                delays.append(max(0, (now-prev-.005)*1000))
                prev=now
        t = asyncio.create_task(ticker())
        await asyncio.sleep(0)
        began = time.perf_counter()
        try:
            await fn()
        finally:
            durations.append((time.perf_counter()-began)*1000)
            alive = False
            await t
        stalls.append(max(delays, default=0))
        calls = dict(store.calls)
        main = dict(store.main_thread_io)
    return dict(median_ms=round(median(durations),1), median_loop_stall_ms=round(median(stalls),1), calls=calls, main_thread_io=main)

async def run(delay, total):
    with tempfile.TemporaryDirectory() as tmp:
        store = CountingStore(str(Path(tmp)/"users.db"),delay)
        DB.USER_STORE=store
        for uid, blade in ((101,"Victory Valkyrie"), (102,"Storm Spriggan")):
            profile=DB._default_profile(str(uid))
            profile.update(inventory=[blade]*total, active_beyblade=blade)
            reconcile(profile)
            store.put_one(str(uid),profile)
            await DB.get_user(uid) # warm and migrate
        a,b=H.FakePlayer(101,"A"),H.FakePlayer(102,"B")
        async def inventory():
            view=await InventoryView.create(a,a)
            view.stop()
        async def battle():
            await BattleSession.create(None,H.FakeChannel(),a,b,H.get_beyblade("Victory Valkyrie"),H.get_beyblade("Storm Spriggan"),payout=False)
        async def chat():
            await ChatXPCog(None)._award(SimpleNamespace(channel=H.FakeChannel(),author=a),101)
        results={}
        for label,fn in (("inventory",inventory),("battle_setup",battle),("chat_xp",chat)):
            results[label]=await measure(store,fn)
        print(json.dumps(results,indent=2))
        store.close()

if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--delay-ms",type=float,default=8)
    parser.add_argument("--copies",type=int,default=500)
    args=parser.parse_args()
    asyncio.run(run(args.delay_ms/1000,args.copies))
