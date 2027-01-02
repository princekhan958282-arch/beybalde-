"""Real marketplace commands, startup cleanup and persistence (SQLite)."""
import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from cogs.economy import shop
from utils import database as DB, marketplace_guard as MG
from utils.bey_components import reconcile, detach_bey
from utils.userstore import UserStore


class MarketplaceGuardTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = UserStore(str(Path(self.tmp.name) / "users.db"))
        self.store.ensure_ready()
        self.patch = patch.object(DB, "USER_STORE", self.store)
        self.patch.start()
        self.cog = shop.MarketplaceCog(None)
        self.seed(1, ["Dranzer", "Victory Valkyrie", "Quitziko"])
        self.seed(2, ["Dranzer"])

    async def asyncTearDown(self):
        self.patch.stop()
        self.store.close()
        self.tmp.cleanup()

    def seed(self, uid, names):
        p = DB._default_profile(str(uid))
        p.update(inventory=names, coins=1_000_000)
        reconcile(p)
        self.store.put_one(str(uid), p)

    def member(self, uid):
        return SimpleNamespace(id=uid, display_name=f"Player {uid}", mention=f"<@{uid}>", bot=False)

    def ctx(self, uid):
        guild = SimpleNamespace(get_member=lambda n: self.member(n), chunked=True,
                                fetch_member=AsyncMock(), fetch_members=AsyncMock())
        return SimpleNamespace(author=self.member(uid), send=AsyncMock(), guild=guild)

    async def sell(self, uid=1, args="Dranzer 1000"):
        ctx = self.ctx(uid)
        await self.cog.sellbey.callback(self.cog, ctx, args=args)
        return ctx

    async def buy(self, uid=2, seller=1, name="Dranzer"):
        ctx = self.ctx(uid)
        await self.cog.buybey.callback(self.cog, ctx, self.member(seller), bey_name=name)
        return ctx

    async def test_limit_and_oversize_timeout_are_durable(self):
        p = await DB.get_user(1)
        await self.sell(args="Dranzer " + "9" * 6000)
        timed = await DB.get_user(1)
        until = MG.timeout_until(timed)
        self.assertTrue(MG.restricted(timed))
        self.assertAlmostEqual(until - MG.time.time(), 86400, delta=5)
        self.assertEqual(p["bey_instances"], timed["bey_instances"])
        self.assertFalse(timed.get("marketplace_listings"))
        await self.sell(args="Dranzer 1000")
        await self.sell(args="Dranzer 999999999999999")
        self.assertEqual(MG.timeout_until(await DB.get_user(1)), until)
        with self.assertRaisesRegex(ValueError, "Stale shop rewards"):
            await DB.update_user(1, p)
        self.cog = shop.MarketplaceCog(None)
        await self.cog.cog_load()
        self.assertEqual(MG.timeout_until(await DB.get_user(1)), until)
        with patch.object(MG.time, "time", return_value=until + 1):
            await self.sell(args="Dranzer 1000")
        self.assertEqual(len((await DB.get_user(1))["marketplace_listings"]), 1)

    async def test_startup_restores_exact_beys_and_keeps_lawful_listing(self):
        orig = await DB.get_user(1)
        def legacy(p):
            for name, price in (("Dranzer", 10**80), ("Victory Valkyrie", 1000), ("Quitziko", 10**13)):
                bundle = detach_bey(p, name, prefer_unequipped=True)
                p.setdefault("marketplace_listings", []).append(dict(
                    bey_name=name, price=price, component_bundle=bundle))
        await DB.mutate_user(1, legacy)
        await self.cog.cog_load()
        fresh = await DB.get_user(1)
        self.assertEqual(set(fresh["inventory"]), {"Dranzer", "Quitziko"})
        self.assertEqual([l["bey_name"] for l in fresh["marketplace_listings"]], ["Victory Valkyrie"])
        originals = {b["instance_id"]: b for b in orig["bey_instances"]}
        self.assertTrue(all(originals[b["instance_id"]] == b for b in fresh["bey_instances"]))
        self.assertEqual(fresh["coins"], orig["coins"])
        self.assertTrue(MG.restricted(fresh))
        self.assertEqual(await self.cog._listings(), [])
        await self.cog.cog_load()
        self.assertEqual(MG.timeout_until(await DB.get_user(1)), MG.timeout_until(fresh))
        self.assertEqual((await DB.get_user(1))["bey_instances"], fresh["bey_instances"])
        ctx = self.ctx(1)
        await self.cog.cancellisting.callback(self.cog, ctx, bey_name="Victory Valkyrie")
        self.assertEqual(set((await DB.get_user(1))["inventory"]), set(orig["inventory"]))

    async def test_legacy_buy_rejects_oversized_price_before_debit(self):
        def legacy(p):
            p.setdefault("marketplace_listings", []).append(dict(bey_name="Dranzer", price=10**90))
        await DB.mutate_user(1, legacy)
        before = await DB.get_user(2)
        ctx = await self.buy()
        self.assertIn("invalid", ctx.send.call_args.args[0])
        self.assertEqual(await DB.get_user(2), before)

    async def test_normal_sale_and_shared_snapshot(self):
        cap = MG.price_cap("Dranzer")
        await self.sell(args="Dranzer 1000")
        with patch.object(shop, "load_projected_profiles", wraps=DB.load_projected_profiles) as load, \
             patch.object(self.store, "load_all", side_effect=AssertionError("full scan")):
            a,b = await asyncio.gather(self.cog._listings(), self.cog._listings())
            self.assertEqual(a,b)
            self.assertEqual(load.call_count, 1)
        self.assertEqual(a, [(1, dict(bey_name="Dranzer", price=1000))])
        ctx = self.ctx(2)
        await self.cog.marketplace.callback(self.cog, ctx)
        ctx.guild.fetch_members.assert_not_called()
        self.assertIn("1k coins", ctx.send.call_args.kwargs["embed"].fields[0].name)
        receipt = await self.buy()
        self.assertIn("1k coins", receipt.send.call_args.kwargs["embed"].description)
        self.assertEqual((await DB.get_user(2))["coins"], 999_000)
        self.assertEqual((await DB.get_user(1))["coins"], 1_000_950)
        self.assertEqual(await self.cog._listings(), [])
        self.assertGreater(cap, 1000)

    async def test_guild_member_batches_cache_and_coalesce(self):
        class Guild:
            chunked = False
            def __init__(self, gid, allowed):
                self.id, self.allowed, self.cache = gid, set(allowed), {}
                self.query_members = AsyncMock(side_effect=self.query)
                self.fetch_member = AsyncMock(side_effect=AssertionError("no sequential REST"))
            def get_member(self, uid):
                return self.cache.get(uid)
            async def query(self, *, user_ids, limit, cache):
                self_outer.assertLessEqual(len(user_ids), 100)
                await asyncio.sleep(.002)
                found = [self_outer.member(uid) for uid in user_ids if uid in self.allowed]
                self.cache.update({m.id: m for m in found})
                return found
        self_outer = self
        guild = Guild(21, [1, 101, 205])
        ids = list(range(1,206))
        first, second = await asyncio.gather(self.cog._guild_members(guild, ids),
                                             self.cog._guild_members(guild, ids))
        self.assertEqual(first, second)
        self.assertEqual(set(first[0]), {1,101,205})
        self.assertFalse(first[1])
        self.assertEqual(guild.query_members.await_count, 3)
        guild.fetch_member.assert_not_awaited()
        # Negative results for other guilds never bleed across servers.
        other = Guild(22, [2])
        res, incomplete = await self.cog._guild_members(other, ids)
        self.assertEqual(set(res), {2})
        self.assertFalse(incomplete)
        # A seller joining since the negative cache was set is seen immediately.
        guild.cache[2] = self.member(2)
        res, _ = await self.cog._guild_members(guild, ids)
        self.assertIn(2,res)
        for key in list(self.cog._absent_members):
            self.cog._absent_members[key] = shop.time.monotonic() - 1
        await self.cog._guild_members(guild, ids)
        self.assertGreater(guild.query_members.await_count,3)

    async def test_gateway_failure_does_not_fan_out_or_cache_failure(self):
        guild = SimpleNamespace(id=23, chunked=False, get_member=lambda uid: None,
                                query_members=AsyncMock(side_effect=asyncio.TimeoutError),
                                fetch_member=AsyncMock())
        ids = list(range(1,31))
        result, incomplete = await self.cog._guild_members(guild, ids)
        self.assertEqual(result,{})
        self.assertTrue(incomplete)
        guild.fetch_member.assert_not_awaited()
        self.assertFalse(self.cog._absent_members)
        await self.cog._guild_members(guild, ids)
        self.assertEqual(guild.query_members.await_count, 2)
        ctx=self.ctx(2)
        ctx.guild=guild
        with patch.object(self.cog, "_listings", AsyncMock(return_value=[
            (uid,{"bey_name":"Dranzer","price":1000}) for uid in ids])):
            await self.cog.marketplace.callback(self.cog, ctx)
        self.assertIn("Couldn't verify",ctx.send.call_args.args[0])

    async def test_lazy_pages_cheap_and_guard_page_bounds(self):
        listings=[(self.member(n),dict(bey_name="Dranzer",price=100+n)) for n in range(1,26)]
        pages=shop.MarketplacePages(listings)
        self.assertEqual(len(pages),4)
        with patch.object(MG.REGISTRY,"find_bey",wraps=MG.REGISTRY.find_bey) as lookup:
            first=pages[0]
            self.assertEqual(len(first.fields),8)
            self.assertEqual(lookup.call_count,8)
            last=pages[3]
            self.assertEqual(len(last.fields),1)
            self.assertEqual(lookup.call_count,9)
        view=shop.ShopView(pages,2)
        inter=SimpleNamespace(response=SimpleNamespace(edit_message=AsyncMock()))
        await view.prev_btn.callback(inter)
        self.assertEqual(view.page,0)
        for _ in range(6):
            await view.next_btn.callback(inter)
        self.assertEqual(view.page,3)
        view.stop()

    async def test_listing_and_cancel_use_one_atomic_read_each(self):
        before=await DB.get_user(1)
        with patch.object(shop,"get_user",side_effect=AssertionError("redundant profile read")):
            await self.sell(args="Dranzer 1000")
            await self.cog.cancellisting.callback(self.cog,self.ctx(1),bey_name="Dranzer")
        after=await DB.get_user(1)
        self.assertEqual({x["instance_id"] for x in before["bey_instances"]},
                         {x["instance_id"] for x in after["bey_instances"]})
        self.assertEqual({x["instance_id"] for x in before["part_instances"]},
                         {x["instance_id"] for x in after["part_instances"]})
        self.assertFalse(after["marketplace_listings"])

    async def test_timeout_blocks_browse_buy_and_sell_not_cancel(self):
        await self.sell(args="Dranzer 1000")
        await DB.mutate_user(2, MG.restrict)
        await self.buy()
        self.assertEqual((await DB.get_user(2))["coins"], 1_000_000)
        ctx = self.ctx(2)
        await self.cog.marketplace.callback(self.cog,ctx)
        self.assertIn("suspended", ctx.send.call_args.args[0])
        await DB.mutate_user(1, MG.restrict)
        self.cog._invalidate_market()
        self.assertEqual(await self.cog._listings(), [])
        await self.cog.cancellisting.callback(self.cog, self.ctx(1), bey_name="Dranzer")
        self.assertIn("Dranzer", (await DB.get_user(1))["inventory"])

    async def test_max_listings_and_parser(self):
        self.assertEqual(MG.parse_price("0"*6000+"100"),100)
        self.assertIsNone(MG.parse_price("²"))
        self.assertIsNone(MG.parse_price("-1"))
        self.assertFalse(MG.valid_price(dict(bey_name="Dranzer", price=0)))
        self.assertFalse(MG.valid_price(dict(bey_name="Dranzer", price=10**100)))
        await DB.mutate_user(1, lambda p: p.update(marketplace_listings=[
            dict(bey_name=f"Test {i}",price=100) for i in range(10)]))
        ctx = await self.sell()
        self.assertIn("Maximum 10", ctx.send.call_args.args[0])
        self.assertIn("Dranzer", (await DB.get_user(1))["inventory"])

    async def test_exact_compact_display_only(self):
        for amount, expected in ((999, "999"), (1000, "1k"), (10000, "10k"),
                                 (12345, "12.345k"), (250000, "250k"),
                                 (1000000, "1M"), (1250000, "1.25M"),
                                 (1000001, "1.000001M"), (1000000000, "1B")):
            self.assertEqual(MG.format_price(amount), expected)
        receipt = await self.sell(args="Dranzer 12345")
        self.assertIn("12.345k coins", receipt.send.call_args.args[0])
        self.assertEqual((await DB.get_user(1))["marketplace_listings"][0]["price"], 12345)
        await self.buy()
        self.assertEqual((await DB.get_user(2))["coins"], 987655)
        self.assertEqual((await DB.get_user(1))["coins"], 1000000 + 12345 - 12345 // 20)
