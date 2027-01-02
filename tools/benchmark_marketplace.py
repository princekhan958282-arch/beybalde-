"""Synthetic 1,000-player market benchmark (local SQLite, simulated Discord).
No live network requests or production profiles. Run python tools/benchmark_marketplace.py.
"""
import asyncio, tempfile, time, statistics, sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from utils.userstore import UserStore
from utils import database as DB
from utils.bey_components import reconcile
from cogs.economy.shop import MarketplaceCog
class Guild:
    id=1234; chunked=False
    def __init__(self, members):
        self.members=set(members); self.cache={}; self.rest=0; self.batch=0
    def get_member(self,uid): return self.cache.get(uid)
    async def fetch_member(self,uid):
        self.rest+=1
        await asyncio.sleep(.015)
        return self._member(uid) if uid in self.members else None
    def _member(self,uid):return SimpleNamespace(id=uid,display_name=f'Player {uid}',bot=False)
    async def query_members(self,*,user_ids,limit,cache):
        self.batch+=1
        await asyncio.sleep(.015)
        out=[self._member(uid) for uid in user_ids if uid in self.members]
        self.cache.update({m.id:m for m in out})
        return out
async def main():
    with tempfile.TemporaryDirectory() as d:
        store=UserStore(str(Path(d)/'users.db'));store.ensure_ready();DB.USER_STORE=store
        p=DB._default_profile('1');p.update(inventory=['Dranzer']*140,active_beyblade='Dranzer',coins=1_000_000);reconcile(p)
        profiles={}
        for uid in range(1,1001):
            row=dict(p,user_id=str(uid))
            if uid<=150:row['marketplace_listings']=[{'bey_name':'Dranzer','price':1000+uid}]
            profiles[str(uid)]=row
        store.put_many(profiles,touch=False)
        print("DB bytes:",Path(store.db_path).stat().st_size)
        for kind, fn in [('full',store.load_all),('projected',lambda:DB.load_projected_profiles('marketplace_listings','marketplace_timeout_until',required_fields=('marketplace_listings',)))]:
            try:
                durations=[]
                for _ in range(3):
                    t=time.perf_counter();result=await asyncio.to_thread(fn);durations.append((time.perf_counter()-t)*1000)
                print(kind,round(statistics.median(durations),1),"ms; rows", len(result))
            except AttributeError:pass
        cog=MarketplaceCog(None);g=Guild(range(1,31))
        ctx=SimpleNamespace(author=SimpleNamespace(id=1000),guild=g,send=AsyncMock())
        for i in range(2):
            t=time.perf_counter();await cog.marketplace.callback(cog,ctx);elapsed=(time.perf_counter()-t)*1000
            print("market",i,round(elapsed,1),"ms; rest",g.rest,"batch",g.batch)
        store.close()
asyncio.run(main())
