"""Exact-copy favorites, persistence and real duplicate-sale confirmation paths."""
import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
import discord
from cogs.ui.inventory_ui import InventoryView
from cogs.spawn.spawn import SpawnCog, BEY_QUICKSELL_VALUE
from cogs.economy import shop
from utils import database as DB, bey_favorites as F, snapshot as SN
from utils import inventory as INV
from utils.bey_components import reconcile, EquipmentError
from utils.userstore import UserStore


class InventoryFavoriteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.temp.name) / "users.db")
        self.store = UserStore(self.path)
        self.store.ensure_ready()
        self.patch = patch.object(DB, "USER_STORE", self.store)
        self.patch.start()
        self.me = SimpleNamespace(id=10, display_name="Tester", mention="<@10>")
        self.ctx = SimpleNamespace(author=self.me, send=AsyncMock(return_value=SimpleNamespace(edit=AsyncMock())))
        p = DB._default_profile("10")
        p.update(inventory=["Dranzer"] * 4 + ["Victory Valkyrie"], active_beyblade="Dranzer", coins=1000000)
        reconcile(p)
        self.ids = [e["instance_id"] for e in p["bey_instances"]]
        self.store.put_one("10", p)

    async def asyncTearDown(self):
        self.patch.stop()
        self.store.close()
        self.temp.cleanup()

    def interaction(self, value):
        i = SimpleNamespace(user=self.me, data={"values": [value]},
                            response=SimpleNamespace(edit_message=AsyncMock(), send_message=AsyncMock()),
                            edit_original_response=AsyncMock(), followup=SimpleNamespace(send=AsyncMock()))
        done = False
        async def ack():
            nonlocal done
            done = True
        i.response.defer = AsyncMock(side_effect=ack)
        i.response.is_done = lambda: done
        return i

    @staticmethod
    def select(view, row):
        return next(c for c in view.children if c.row == row and isinstance(c, discord.ui.Select))

    async def test_refresh_same_name_boss_copies_by_exact_id(self):
        from cogs.battle.boss import boss_copy as BC, boss_info as BI
        import random
        a = BC.roll_copy(BI.REGISTRY["drakos"], rng=random.Random(1))
        b = BC.roll_copy(BI.REGISTRY["drakos"], rng=random.Random(2))
        await DB.mutate_user(10, lambda p: [BC.grant_copy(p, e) for e in (a,b)])
        view = await InventoryView.create(self.me,self.me)
        old = view._cache["copy"][-1]
        self.assertEqual(view._find_refreshed(old)["id"], old["id"])

    async def test_boss_copy_sell_requires_confirmation_and_pays_exact_roll_once(self):
        from cogs.battle.boss import boss_copy as BC, boss_info as BI
        import random, asyncio
        a = BC.roll_copy(BI.REGISTRY["drakos"], rng=random.Random(1))
        b = BC.roll_copy(BI.REGISTRY["drakos"], rng=random.Random(2))
        await DB.mutate_user(10, lambda p: [BC.grant_copy(p,e) for e in (a,b)])
        v = await InventoryView.create(self.me,self.me)
        await self.select(v,0).callback(self.interaction("copy"))
        target = v._page_items()[-1]
        await self.select(v,2).callback(self.interaction(str(len(v._page_items())-1)))
        self.assertEqual(v.detail["id"], target["id"])
        await self.select(v,0).callback(self.interaction("sell"))
        self.assertEqual(len((await DB.get_user(10))["boss_copies"]), 2)
        cancel = next(c for c in v.children if isinstance(c,discord.ui.Button) and c.label=="Cancel")
        await cancel.callback(self.interaction(""))
        self.assertEqual(len((await DB.get_user(10))["boss_copies"]), 2)
        await self.select(v,0).callback(self.interaction("sell"))
        confirm = next(c for c in v.children if isinstance(c,discord.ui.Button) and "Confirm Sell" in c.label)
        await asyncio.gather(confirm.callback(self.interaction("")), confirm.callback(self.interaction("")))
        p = await DB.get_user(10)
        self.assertEqual(len(p["boss_copies"]),1)
        self.assertNotEqual(p["boss_copies"][0]["id"],target["id"])
        self.assertEqual(p["coins"], 1000000 + BC.sell_value(target["copy"],target["src"]))

    async def test_star_exact_copy_from_select_and_browse(self):
        view = await InventoryView.create(self.me, self.me)
        await self.select(view, 2).callback(self.interaction("0"))
        await self.select(view, 2).callback(self.interaction(self.ids[2]))
        add = self.interaction("favorite")
        await self.select(view, 0).callback(add)
        add.response.defer.assert_awaited_once()
        add.edit_original_response.assert_awaited_once()
        self.assertEqual(F.favorite_ids(await DB.get_user(10)), {self.ids[2]})
        self.assertTrue(view.detail["favorite"])
        self.assertIn("protected from automatic selling", view.build_embed().description)
        await self.select(view, 0).callback(self.interaction("back"))
        self.assertEqual([o.value for o in self.select(view, 2).options if "⭐" in o.label], [self.ids[2]])
        fav = next(c for c in view.children if isinstance(c, discord.ui.Button) and c.label == "⭐ Favorites")
        await fav.callback(self.interaction(""))
        self.assertEqual(view.category, "favorite")
        self.assertEqual(view._items()[0]["instances"], [self.ids[2]])
        await self.select(view, 2).callback(self.interaction("0"))
        self.assertEqual(view.detail["instance_id"], self.ids[2])
        await self.select(view, 0).callback(self.interaction("favorite"))
        self.assertEqual(F.favorite_ids(await DB.get_user(10)), set())
        self.assertEqual(view._items(), [])

    async def test_private_view_cannot_star_other_players_bey(self):
        await DB.mutate_user(10, lambda p: F.set_favorite(p, self.ids[2], True))
        viewer = SimpleNamespace(id=11, display_name="Other")
        view = await InventoryView.create(viewer, self.me)
        self.assertNotIn("favorite", [o.value for o in self.select(view,0).options])
        self.assertNotIn("⭐", view.build_embed().description)
        self.assertFalse(any(getattr(c,"label","") == "⭐ Favorites" for c in view.children))

    async def test_persistence_across_stale_save_restart_and_bey_snapshot(self):
        stale = await DB.get_user(10)
        await DB.mutate_user(10, lambda p: F.set_favorite(p, self.ids[2], True))
        stale["xp"] += 5
        await DB.update_user(10, stale)
        saved = SN.collect()
        self.store.close()
        self.store = UserStore(self.path)
        self.store.ensure_ready()
        with patch.object(DB, "USER_STORE", self.store):
            self.assertEqual(F.favorite_ids(await DB.get_user(10)), {self.ids[2]})
            await DB.mutate_user(10, lambda p: F.set_favorite(p, self.ids[2], False))
            await SN.restore(saved, ["beys"])
            self.assertEqual(F.favorite_ids(await DB.get_user(10)), {self.ids[2]})

    async def test_duplicate_sale_revalidates_star_after_preview_and_pays_actual(self):
        await DB.mutate_user(10, lambda p: F.set_favorite(p, self.ids[1], True))
        async def confirm(view):
            # Star another before confirmation; never sell it or credit it.
            await DB.mutate_user(10, lambda p: F.set_favorite(p, self.ids[2], True))
            view.confirmed = True
        with patch.object(discord.ui.View, "wait", confirm):
            await SpawnCog.duplicate_sell.callback(SpawnCog(None), self.ctx)
        p = await DB.get_user(10)
        self.assertEqual({e["instance_id"] for e in p["bey_instances"]}, set(self.ids) - {self.ids[3]})
        rarity = DB.get_beyblade("Dranzer")["rarity"]
        self.assertEqual(p["coins"], 1000000 + BEY_QUICKSELL_VALUE[rarity])
        self.assertEqual(F.favorite_ids(p), {self.ids[1], self.ids[2]})

    async def test_spawn_prompt_sells_only_caught_copy_not_new_favorite(self):
        caught = DB.add_beyblade_instance_to_inventory(10, "Dranzer")
        self.assertIsNotNone(caught)
        newer = DB.add_beyblade_instance_to_inventory(10, "Dranzer")
        async def confirm(view):
            await DB.mutate_user(10, lambda p: F.set_favorite(p, caught, True))
            view.sell_duplicate = True
        with patch.object(discord.ui.View, "wait", confirm):
            await SpawnCog(None)._prompt_spawn_duplicate_sale(self.ctx, self.me, DB.get_beyblade("Dranzer"), "Rare", caught)
        p = await DB.get_user(10)
        self.assertIn(caught, F.favorite_ids(p))
        self.assertIn(newer, {e["instance_id"] for e in p["bey_instances"]})
        self.assertEqual(p["coins"], 1000000)

    async def test_booster_only_sells_new_extra_unstarred(self):
        await DB.mutate_user(10, lambda p: F.set_favorite(p, self.ids[1], True))
        blade = DB.get_beyblade("Dranzer")
        async def confirm(view):
            view.sell_duplicates = True
        with patch.object(shop, "_load_booster_pool", return_value=[blade]), \
             patch.object(shop, "_weighted_roll", return_value=[blade] * shop.BOOSTER_PACK_ROLLS), \
             patch.object(shop, "_roll_hidden", return_value=None), patch.object(discord.ui.View, "wait", confirm):
            await shop.BoosterCog.booster.callback(shop.BoosterCog(None), self.ctx, 2)
        p = await DB.get_user(10)
        self.assertTrue(set(self.ids) <= {e["instance_id"] for e in p["bey_instances"]})
        self.assertEqual(len(p["bey_instances"]), 6)
        self.assertEqual(p["coins"], 1000000 - 2 * shop.BOOSTER_PACK_PRICE + shop.BEY_QUICKSELL_VALUE[blade["rarity"]])
        self.assertEqual(F.favorite_ids(p), {self.ids[1]})

    async def test_quicksell_favorite_cannot_be_chosen_by_name(self):
        await DB.mutate_user(10, lambda p: [F.set_favorite(p, iid, True) for iid in self.ids[1:4]])
        await shop.ShopCog.quicksell.callback(shop.ShopCog(None), self.ctx, bey_name="Dranzer")
        self.assertEqual(len((await DB.get_user(10))["bey_instances"]), 5)

    async def test_quicksell_unstarred_copy_and_revalidate_on_confirmation(self):
        # Equipped copy 0 and starred copy 1 are never candidates.
        await DB.mutate_user(10, lambda p: F.set_favorite(p, self.ids[1], True))
        async def confirm_and_star(view):
            await DB.mutate_user(10, lambda p: F.set_favorite(p, self.ids[2], True))
            view.confirmed = True
        with patch.object(discord.ui.View, "wait", confirm_and_star):
            await shop.ShopCog.quicksell.callback(shop.ShopCog(None), self.ctx, bey_name="Dranzer")
        p = await DB.get_user(10)
        self.assertEqual(p["coins"], 1000000)
        self.assertEqual(len(p["bey_instances"]), 5)

        async def confirm(view):
            view.confirmed = True
        with patch.object(discord.ui.View, "wait", confirm):
            await shop.ShopCog.quicksell.callback(shop.ShopCog(None), self.ctx, bey_name="Dranzer")
        p = await DB.get_user(10)
        self.assertEqual({e["instance_id"] for e in p["bey_instances"]}, set(self.ids) - {self.ids[3]})
        self.assertEqual(F.favorite_ids(p), {self.ids[1], self.ids[2]})
        self.assertEqual(p["coins"], 1000000 + shop.BEY_QUICKSELL_VALUE[DB.get_beyblade("Dranzer")["rarity"]])

    async def test_auto_sale_does_not_pay_twice_or_replace_missing_ids(self):
        prices = {self.ids[1]: 250, self.ids[2]: 250}
        first = await DB.mutate_user(10, lambda p: F.settle_auto_sale(p, prices))
        self.assertEqual(first[1], 500)
        second = await DB.mutate_user(10, lambda p: F.settle_auto_sale(p, prices))
        self.assertEqual(second[1], 0)
        self.assertEqual(second[2], first[2])
        self.assertEqual(len((await DB.get_user(10))["bey_instances"]), 3)
        with self.assertRaises(EquipmentError):
            await DB.mutate_user(10, lambda p: F.set_favorite(p, self.ids[1], True))


class AtomicShopRewards(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = UserStore(str(Path(self.temp.name) / 'users.db'))
        self.store.ensure_ready()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self.store.close)
        p = patch.object(DB, 'USER_STORE', self.store)
        p.start()
        self.addCleanup(p.stop)
        self.user = SimpleNamespace(id=591, mention='<@591>', display_name='Tester')

    def seed(self, coins, count=1):
        p = DB._default_profile(str(self.user.id))
        p.update(coins=coins, inventory=['Dranzer'] * count,
                 active_beyblade='Dranzer' if count else None)
        reconcile(p)
        self.store.put_one(str(self.user.id), p)
        return p

    def context(self):
        return SimpleNamespace(author=self.user, send=AsyncMock(return_value=SimpleNamespace(edit=AsyncMock())))

    def concurrent_reads(self):
        # Force the old two-step path to observe the SAME profile snapshot.
        # Atomic commands never call this read helper, so they run normally.
        read_count = 0
        both = asyncio.Event()
        async def get_user(uid):
            nonlocal read_count
            p = await DB.get_user(uid)
            read_count += 1
            if read_count == 2:
                both.set()
            await asyncio.wait_for(both.wait(), timeout=3)
            return p
        return patch.object(shop, 'get_user', new=get_user)

    async def test_simultaneous_booster_requests_only_charge_affordable_order(self):
        seed = self.seed(shop.BOOSTER_PACK_PRICE)
        cog = shop.BoosterCog(None)
        a, b = self.context(), self.context()
        blade = DB.get_beyblade('Victory Valkyrie X')
        with self.concurrent_reads(), patch.object(shop, '_load_booster_pool', return_value=[blade]), \
             patch.object(shop, '_weighted_roll', side_effect=lambda *a: [blade] * shop.BOOSTER_PACK_ROLLS), \
             patch.object(shop, '_roll_hidden', return_value=None):
            await asyncio.gather(shop.BoosterCog.booster.callback(cog, a, 1),
                                 shop.BoosterCog.booster.callback(cog, b, 1))
        fresh = await DB.get_user(self.user.id)
        self.assertEqual(fresh['coins'], 0)
        self.assertEqual(len(fresh['inventory']), 2)
        self.assertEqual(len(fresh['part_instances']), len(seed['part_instances']) + 2)
        receipts = [c for ctx in [a, b] for c in ctx.send.call_args_list if 'embed' in c.kwargs]
        failures = [str(c.args[0]) for ctx in [a, b] for c in ctx.send.call_args_list if c.args]
        self.assertEqual(len(receipts), 1)
        self.assertTrue(any('short by' in msg for msg in failures))

    async def test_simultaneous_booster_requests_preserve_both_paid_packs(self):
        seed = self.seed(shop.BOOSTER_PACK_PRICE * 2)
        cog = shop.BoosterCog(None)
        a, b = self.context(), self.context()
        blade = DB.get_beyblade('Victory Valkyrie X')
        with self.concurrent_reads(), patch.object(shop, '_load_booster_pool', return_value=[blade]), \
             patch.object(shop, '_weighted_roll', side_effect=lambda *a: [blade] * shop.BOOSTER_PACK_ROLLS), \
             patch.object(shop, '_roll_hidden', return_value=None):
            await asyncio.gather(shop.BoosterCog.booster.callback(cog, a, 1),
                                 shop.BoosterCog.booster.callback(cog, b, 1))
        fresh = await DB.get_user(self.user.id)
        self.assertEqual(fresh['coins'], 0)
        self.assertEqual(fresh['inventory'].count(blade['name']), 2)
        self.assertEqual(len({e['instance_id'] for e in fresh['bey_instances']}), 3)
        self.assertEqual(len(fresh['part_instances']), len(seed['part_instances']) + 4)

    async def test_simultaneous_daily_claims_have_one_success_receipt(self):
        self.seed(100)
        cog = shop.ShopCog(None)
        a, b = self.context(), self.context()
        with self.concurrent_reads(), patch.object(shop.random, 'randint', return_value=3000):
            await asyncio.gather(shop.ShopCog.daily.callback(cog, a),
                                 shop.ShopCog.daily.callback(cog, b))
        fresh = await DB.get_user(self.user.id)
        self.assertEqual(fresh['coins'], 3100)
        receipts = [c for ctx in [a, b] for c in ctx.send.call_args_list if 'embed' in c.kwargs]
        failures = [str(c.args[0]) for ctx in [a, b] for c in ctx.send.call_args_list if c.args]
        self.assertEqual(len(receipts), 1)
        self.assertTrue(any('already claimed' in msg for msg in failures))

    async def test_booster_rechecks_last_available_storage_slot(self):
        self.seed(shop.BOOSTER_PACK_PRICE * 2, count=2)
        cog = shop.BoosterCog(None)
        a, b = self.context(), self.context()
        blade = DB.get_beyblade('Victory Valkyrie X')
        with self.concurrent_reads(), patch.object(INV, 'BASE_INVENTORY_SLOTS', 2), \
             patch.object(shop, '_load_booster_pool', return_value=[blade]), \
             patch.object(shop, '_weighted_roll', side_effect=lambda *a: [blade] * shop.BOOSTER_PACK_ROLLS), \
             patch.object(shop, '_roll_hidden', return_value=None):
            await asyncio.gather(shop.BoosterCog.booster.callback(cog, a, 1),
                                 shop.BoosterCog.booster.callback(cog, b, 1))
            fresh = await DB.get_user(self.user.id)
            self.assertEqual(INV.free(fresh), 0)
        self.assertEqual(len(fresh['inventory']), 3)
        self.assertEqual(fresh['coins'], shop.BOOSTER_PACK_PRICE)
        failures = [str(c.args[0]) for ctx in [a, b] for c in ctx.send.call_args_list if c.args]
        self.assertTrue(any('inventory is **full**' in msg for msg in failures))

    async def test_daily_and_booster_update_same_live_balance(self):
        self.seed(shop.BOOSTER_PACK_PRICE)
        a, b = self.context(), self.context()
        blade = DB.get_beyblade('Victory Valkyrie X')
        with self.concurrent_reads(), patch.object(shop.random, 'randint', return_value=3000), \
             patch.object(shop, '_load_booster_pool', return_value=[blade]), \
             patch.object(shop, '_weighted_roll', side_effect=lambda *a: [blade] * shop.BOOSTER_PACK_ROLLS), \
             patch.object(shop, '_roll_hidden', return_value=None):
            await asyncio.gather(shop.ShopCog.daily.callback(shop.ShopCog(None), a),
                                 shop.BoosterCog.booster.callback(shop.BoosterCog(None), b, 1))
        fresh = await DB.get_user(self.user.id)
        self.assertEqual(fresh['coins'], 3000)
        self.assertIn('last_daily', fresh)
        self.assertIn(blade['name'], fresh['inventory'])

    async def test_failed_pack_roll_cannot_take_coins_or_partial_grants(self):
        seed = self.seed(shop.BOOSTER_PACK_PRICE * 2)
        blade = DB.get_beyblade('Victory Valkyrie X')
        ctx = self.context()
        with patch.object(shop, '_load_booster_pool', return_value=[blade]), \
             patch.object(shop, '_weighted_roll', side_effect=[[blade] * shop.BOOSTER_PACK_ROLLS, RuntimeError('roll failure')]), \
             patch.object(shop, '_roll_hidden', return_value=None):
            with self.assertRaisesRegex(RuntimeError, 'roll failure'):
                await shop.BoosterCog.booster.callback(shop.BoosterCog(None), ctx, 2)
        fresh = await DB.get_user(self.user.id)
        self.assertEqual(fresh['coins'], seed['coins'])
        self.assertEqual(fresh['inventory'], seed['inventory'])
        self.assertEqual(fresh['bey_instances'], seed['bey_instances'])
        ctx.send.assert_not_called()

    async def test_quicksell_legacy_dictionary_inventory_uses_exact_copy(self):
        seed = self.seed(100)
        def grant(p):
            p['inventory'].append({'name': 'Victory Valkyrie', 'parts': {}})
        await DB.mutate_user(self.user.id, grant)
        async def confirm(view):
            view.confirmed = True
        with patch.object(discord.ui.View, 'wait', confirm):
            await shop.ShopCog.quicksell.callback(shop.ShopCog(None), self.context(), bey_name='Victory Valkyrie')
        fresh = await DB.get_user(self.user.id)
        self.assertEqual(fresh['inventory'], ['Dranzer'])
        self.assertEqual(fresh['bey_instances'], seed['bey_instances'])
        self.assertEqual(fresh['coins'], 100 + shop.BEY_QUICKSELL_VALUE[DB.get_beyblade('Victory Valkyrie')['rarity']])


    async def test_market_listing_legacy_dictionary_copy_keeps_active_copy(self):
        seed = self.seed(100)
        await DB.mutate_user(self.user.id, lambda p: p['inventory'].append({'name': 'Dranzer', 'parts': {}}))
        before = await DB.get_user(self.user.id)
        cog, ctx = shop.MarketplaceCog(None), self.context()
        await shop.MarketplaceCog.sellbey.callback(cog, ctx, args='Dranzer 500')
        fresh = await DB.get_user(self.user.id)
        self.assertEqual(fresh['bey_instances'], seed['bey_instances'])
        self.assertEqual(fresh['marketplace_listings'][0]['component_bundle']['bey_instance'], before['bey_instances'][1])
        self.assertEqual(fresh['coins'], 100)
        await shop.MarketplaceCog.cancellisting.callback(cog, ctx, bey_name='Dranzer')
        fresh = await DB.get_user(self.user.id)
        self.assertEqual(fresh['inventory'], before['inventory'])
        self.assertEqual(fresh['bey_instances'], before['bey_instances'])
        self.assertEqual(fresh['marketplace_listings'], [])

    async def test_stale_legacy_save_cannot_erase_booster_or_daily_rewards(self):
        self.seed(shop.BOOSTER_PACK_PRICE)
        saved_before = await DB.get_user(self.user.id)
        blade = DB.get_beyblade('Victory Valkyrie X')
        with patch.object(shop, '_load_booster_pool', return_value=[blade]), \
             patch.object(shop, '_weighted_roll', side_effect=lambda *a: [blade] * shop.BOOSTER_PACK_ROLLS), \
             patch.object(shop, '_roll_hidden', return_value=None):
            await shop.BoosterCog.booster.callback(shop.BoosterCog(None), self.context(), 1)
        saved_before['xp'] += 50
        with self.assertRaisesRegex(ValueError, 'Stale shop rewards'):
            await DB.update_user(self.user.id, saved_before)
        after_pack = await DB.get_user(self.user.id)
        self.assertEqual(after_pack['coins'], 0)
        self.assertIn(blade['name'], after_pack['inventory'])
        with patch.object(shop.random, 'randint', return_value=3000):
            await shop.ShopCog.daily.callback(shop.ShopCog(None), self.context())
        after_pack['xp'] += 50
        with self.assertRaisesRegex(ValueError, 'Stale shop rewards'):
            await DB.update_user(self.user.id, after_pack)
        fresh = await DB.get_user(self.user.id)
        self.assertEqual(fresh['coins'], 3000)
        self.assertIn('last_daily', fresh)
        self.assertIn(blade['name'], fresh['inventory'])
        # A freshly fetched legacy snapshot still saves normally.
        fresh['xp'] += 50
        await DB.update_user(self.user.id, fresh)
        self.assertEqual((await DB.get_user(self.user.id))['xp'], fresh['xp'])
