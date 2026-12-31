"""Real marketplace commands, startup cleanup and persistence (SQLite)."""
import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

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
        with patch.object(shop, "load_users", wraps=DB.load_users) as load:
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
