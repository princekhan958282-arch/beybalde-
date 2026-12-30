"""Bulk sell from the real inventory panel, with SQLite profile settlement."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord
from cogs.ui.inventory_ui import InventoryView
from cogs.economy.shop import BEY_QUICKSELL_VALUE
from utils import database as DB, bey_favorites as F
from utils.bey_bulk_sale import build_quote, settle_bulk_sale
from utils.bey_components import reconcile
from utils.character_registry import REGISTRY
from utils.userstore import UserStore


class BulkSaleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = UserStore(str(Path(self.temp.name) / "users.db"))
        self.store.ensure_ready()
        self.patch = patch.object(DB, "USER_STORE", self.store)
        self.patch.start()
        self.me = SimpleNamespace(id=810, display_name="Tester")
        self.seed(["Dranzer"] + ["Victory Valkyrie"] * 57)

    async def asyncTearDown(self):
        self.patch.stop()
        self.store.close()
        self.temp.cleanup()

    def seed(self, names):
        p = DB._default_profile(str(self.me.id))
        p.update(inventory=names, active_beyblade=names[0] if names else None, coins=100)
        reconcile(p)
        self.store.put_one(str(self.me.id), p)
        self.ids = [e["instance_id"] for e in p["bey_instances"]]
        return p

    def interaction(self, values=None, user=None):
        i = SimpleNamespace(user=user or self.me, data={"values": values or []},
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
    def button(view, label):
        return next(c for c in view.children if isinstance(c, discord.ui.Button) and c.label.startswith(label))

    @staticmethod
    def selector(view):
        return next(c for c in view.children if isinstance(c, discord.ui.Select))

    async def open(self):
        view = await InventoryView.create(self.me, self.me)
        inter = self.interaction()
        await self.button(view, "💰 Bulk Sell").callback(inter)
        inter.response.defer.assert_awaited_once()
        self.assertIsNotNone(view.bulk_sale)
        return view

    async def test_stale_profile_write_cannot_resurrect_sold_beys(self):
        cached = await DB.get_user(self.me.id)
        quote = build_quote(cached, self.me.id)
        sold, earned, balance = await DB.mutate_user(
            self.me.id, lambda p: settle_bulk_sale(p, self.me.id, quote))
        self.assertEqual(len(sold), 57)
        cached["xp"] += 10
        with self.assertRaisesRegex(ValueError, "Stale .*sale"):
            await DB.update_user(self.me.id, cached)
        fresh = await DB.get_user(self.me.id)
        self.assertEqual(fresh["inventory"], ["Dranzer"])
        self.assertEqual(fresh["coins"], balance)

    async def test_sale_receipt_survives_discord_edit_failure(self):
        view = await self.open()
        await self.button(view, "Select All").callback(self.interaction())
        await self.button(view, "Preview Sale").callback(self.interaction())
        inter = self.interaction()
        inter.edit_original_response.side_effect = discord.HTTPException(
            SimpleNamespace(status=500, reason="Server Error"), "test failure")
        await self.button(view, "Confirm Sell 57").callback(inter)
        self.assertEqual((await DB.get_user(self.me.id))["inventory"], ["Dranzer"])
        inter.followup.send.assert_awaited_once()
        self.assertIn("57", str(inter.followup.send.call_args))

    async def test_transaction_failure_has_explicit_message_and_no_sale(self):
        view = await self.open()
        await self.button(view, "Select All").callback(self.interaction())
        await self.button(view, "Preview Sale").callback(self.interaction())
        inter = self.interaction()
        with patch("cogs.ui.inventory_bulk_sale.mutate_user", AsyncMock(side_effect=RuntimeError("db offline"))):
            await self.button(view, "Confirm Sell 57").callback(inter)
        inter.followup.send.assert_awaited_once()
        self.assertIn("Couldn't verify the sale", str(inter.followup.send.call_args))
        self.assertEqual(len((await DB.get_user(self.me.id))["inventory"]),58)
        self.assertIsNone(view.bulk_sale.preview)

    async def test_chat_xp_and_bulk_sale_do_not_clobber_inventory_or_coins(self):
        import asyncio
        from cogs.economy import chat_xp
        from utils import trainer_levels as TL
        quote = build_quote(await DB.get_user(self.me.id), self.me.id)
        message = SimpleNamespace(channel=SimpleNamespace(send=AsyncMock()), author=self.me)
        cog = chat_xp.ChatXPCog(None)
        with patch.object(chat_xp.random, "randint", return_value=50):
            _, outcome = await asyncio.gather(cog._award(message, self.me.id),
                DB.mutate_user(self.me.id, lambda p: settle_bulk_sale(p,self.me.id,quote)))
        p = await DB.get_user(self.me.id)
        self.assertEqual(p["inventory"], ["Dranzer"])
        self.assertEqual(len(outcome[0]),57)
        self.assertEqual(p["xp"],50)
        self.assertEqual(p["bey_progress"]["Dranzer"]["xp"],50)
        self.assertEqual(p["coins"],100 + outcome[1] + TL.level_up_payout(TL.level_from_xp(0), TL.level_from_xp(50)))

    async def test_two_rapid_confirmation_clicks_pay_once(self):
        import asyncio
        view = await self.open()
        await self.button(view, "Select All").callback(self.interaction())
        await self.button(view, "Preview Sale").callback(self.interaction())
        first, second = self.interaction(), self.interaction()
        confirm = self.button(view, "Confirm Sell 57")
        await asyncio.gather(confirm.callback(first), confirm.callback(second))
        p = await DB.get_user(self.me.id)
        price = BEY_QUICKSELL_VALUE[DB.get_beyblade("Victory Valkyrie")["rarity"]]
        self.assertEqual(p["coins"], 100 + price * 57)
        self.assertEqual(p["inventory"], ["Dranzer"])

    async def test_select_57_whole_stack_and_confirm_exact_value(self):
        view = await self.open()
        options = self.selector(view).options
        group = next(o for o in options if "Victory Valkyrie" in o.label)
        self.assertIn("×57", group.label)
        await self.selector(view).callback(self.interaction([group.value]))
        self.assertEqual(view.bulk_sale._totals()[0], 57)
        self.assertEqual(len((await DB.get_user(self.me.id))["inventory"]), 58)
        await self.button(view, "Preview Sale").callback(self.interaction())
        self.assertIn("Victory Valkyrie ×57", view.build_embed().description)
        confirm = self.button(view, "Confirm Sell 57")
        await confirm.callback(self.interaction())
        p = await DB.get_user(self.me.id)
        self.assertEqual(p["inventory"], ["Dranzer"])
        value = BEY_QUICKSELL_VALUE[DB.get_beyblade("Victory Valkyrie")["rarity"]]
        self.assertEqual(p["coins"], 100 + 57 * value)
        self.assertEqual(len(p["part_instances"]), 116)
        self.assertIn("Sold **57 Beyblade(s)**", view.build_embed().description)
        # A stale confirmation cannot charge or sell again.
        await confirm.callback(self.interaction())
        self.assertEqual((await DB.get_user(self.me.id))["coins"], p["coins"])
        await self.button(view, "↩ Return").callback(self.interaction())
        self.assertIsNone(view.bulk_sale)
        self.assertEqual(view._count_items(view._all_items()), 1)

    async def test_select_all_keeps_favorites_and_revalidates_new_stars(self):
        await DB.mutate_user(self.me.id, lambda p: F.set_favorite(p, self.ids[1], True))
        view = await self.open()
        await self.button(view, "Select All").callback(self.interaction())
        self.assertEqual(view.bulk_sale._totals()[0], 56)
        await self.button(view, "Preview Sale").callback(self.interaction())
        await DB.mutate_user(self.me.id, lambda p: F.set_favorite(p, self.ids[2], True))
        newly_added = DB.add_beyblade_instance_to_inventory(self.me.id, "Victory Valkyrie")
        await self.button(view, "Confirm Sell 56").callback(self.interaction())
        p = await DB.get_user(self.me.id)
        self.assertEqual({e["instance_id"] for e in p["bey_instances"]},
                         {self.ids[0], self.ids[1], self.ids[2], newly_added})
        self.assertEqual(F.favorite_ids(p), {self.ids[1], self.ids[2]})
        self.assertIn("**1** protected", view.build_embed().description)

    async def test_select_all_across_multiple_pages_and_cancel(self):
        names = [b["name"] for b in REGISTRY.load("bey").values()
                 if b.get("rarity") in BEY_QUICKSELL_VALUE and not b.get("owner_ids")][:40]
        self.seed(names)
        view = await self.open()
        self.assertGreater(view.bulk_sale._pages(), 1)
        first = self.selector(view).options[0]
        await self.selector(view).callback(self.interaction([first.value]))
        await self.button(view, "Next").callback(self.interaction())
        another = self.selector(view).options[0]
        await self.selector(view).callback(self.interaction([another.value]))
        self.assertEqual(view.bulk_sale.selected, {first.value, another.value})
        await self.button(view, "Select All").callback(self.interaction())
        self.assertEqual(len(view.bulk_sale.selected), len(view.bulk_sale.groups))
        await self.button(view, "Preview Sale").callback(self.interaction())
        self.assertGreater(view.bulk_sale._pages(), 1)
        await self.button(view, "Next").callback(self.interaction())
        self.assertIn("Page 2/", view.build_embed().footer.text)
        await self.button(view, "Cancel").callback(self.interaction())
        self.assertIsNone(view.bulk_sale)
        self.assertEqual((await DB.get_user(self.me.id))["inventory"], names)

    async def test_two_thousand_copy_stack_and_component_limits(self):
        self.seed(["Dranzer"] + ["Victory Valkyrie"] * 1999)
        view = await self.open()
        await self.button(view, "Select All").callback(self.interaction())
        self.assertEqual(view.bulk_sale._totals()[0], 1999)
        for components in view.to_components():
            self.assertLessEqual(len(components["components"]), 5)
            for component in components["components"]:
                if "options" in component:
                    self.assertLessEqual(len(component["options"]), 25)
                    self.assertTrue(all(1 <= len(o["label"]) <= 100 for o in component["options"]))
        self.assertLessEqual(len(view.build_embed().description), 4096)
        await self.button(view, "Preview Sale").callback(self.interaction())
        self.assertIn("×1,999", view.build_embed().description)
        await self.button(view, "Confirm Sell 1,999").callback(self.interaction())
        p = await DB.get_user(self.me.id)
        self.assertEqual(p["inventory"], ["Dranzer"])
        self.assertEqual(len(p["part_instances"]), 4000)

    async def test_foreign_inventory_and_protected_rarities(self):
        exclusive = next(b["name"] for b in REGISTRY.load("bey").values() if b["rarity"] == "Exclusive")
        owner_bound = next(b["name"] for b in REGISTRY.load("bey").values() if b.get("owner_ids"))
        p = self.seed(["Dranzer", exclusive, owner_bound, "Victory Valkyrie"])
        view = await InventoryView.create(SimpleNamespace(id=811, display_name="Other"), self.me)
        self.assertFalse(any(getattr(c,"label","") == "💰 Bulk Sell" for c in view.children))
        quote = build_quote(p, self.me.id)
        self.assertEqual([g.name for g in quote], ["Victory Valkyrie"])

    async def test_preview_skips_missing_ids_not_newly_acquired_or_price_changed(self):
        p = await DB.get_user(self.me.id)
        quote = build_quote(p, self.me.id)
        new_id = DB.add_beyblade_instance_to_inventory(self.me.id, "Victory Valkyrie")
        with patch.dict(BEY_QUICKSELL_VALUE, {quote[0].rarity: quote[0].price + 1}):
            sold, earned, _ = await DB.mutate_user(self.me.id, lambda p: settle_bulk_sale(p, self.me.id, quote))
        self.assertEqual((sold, earned), ([],0))
        self.assertIn(new_id, {e["instance_id"] for e in (await DB.get_user(self.me.id))["bey_instances"]})

    async def test_corrupted_and_deck_copies_preserved(self):
        from utils.corruption_progress import begin_fusion, bey_id
        from utils.bey_deck import set_deck_slot
        p = self.seed(["Dranzer", "Draciel F", "Draciel F", "Dranzer", "Dranzer"])
        def protected(p):
            set_deck_slot(p, 1, instance_id=self.ids[1])
            begin_fusion(p, self.ids[3], bey_id(DB.get_beyblade("Dranzer")), now=0)
        await DB.mutate_user(self.me.id, protected)
        p = await DB.get_user(self.me.id)
        quote = build_quote(p, self.me.id)
        ids = {iid for g in quote for iid in g.ids}
        self.assertEqual(ids, {self.ids[2], self.ids[4]})
        sold, _, _ = await DB.mutate_user(self.me.id, lambda p: settle_bulk_sale(p,self.me.id,quote))
        self.assertEqual({e["instance_id"] for e in sold}, ids)
        self.assertEqual({e["instance_id"] for e in (await DB.get_user(self.me.id))["bey_instances"]},
                         {self.ids[0],self.ids[1],self.ids[3]})

    def duplicate_context(self):
        self.me.mention = '<@810>'
        return SimpleNamespace(author=self.me, send=AsyncMock(return_value=SimpleNamespace(edit=AsyncMock())))

    async def test_duplicatesell_obeys_bulk_protection_and_never_falls_back_to_common(self):
        from cogs.spawn.spawn import SpawnCog
        from utils.corruption_progress import CS_PLUS_KEY
        self.seed(['Dranzer', 'Void Longinus', 'Void Longinus', 'Janus Bahamut', 'Janus Bahamut',
                   'Obsolete unpriced Bey', 'Obsolete unpriced Bey', 'Storm Spriggan', 'Storm Spriggan',
                   'Victory Valkyrie', 'Victory Valkyrie'])
        await DB.mutate_user(self.me.id, lambda p: p.update({CS_PLUS_KEY: True}))
        ctx = self.duplicate_context()
        async def confirm(view):
            view.confirmed = True
        with patch.object(discord.ui.View, 'wait', confirm):
            await SpawnCog.duplicate_sell.callback(SpawnCog(None), ctx)
        fresh = await DB.get_user(self.me.id)
        for name in ('Void Longinus', 'Janus Bahamut', 'Obsolete unpriced Bey', 'Storm Spriggan'):
            self.assertEqual(fresh['inventory'].count(name), 2, name)
        self.assertEqual(fresh['inventory'].count('Victory Valkyrie'), 1)
        self.assertEqual(fresh['coins'], 100 + BEY_QUICKSELL_VALUE[DB.get_beyblade('Victory Valkyrie')['rarity']])
        desc = ctx.send.call_args_list[0].kwargs['embed'].description
        self.assertIn('Victory Valkyrie', desc)
        for name in ('Void Longinus', 'Janus Bahamut', 'Storm Spriggan', 'Obsolete unpriced Bey'):
            self.assertNotIn(name, desc)

    async def test_caught_duplicate_protected_legacy_storm_spriggan_is_not_offered(self):
        from cogs.spawn.spawn import SpawnCog
        from utils.corruption_progress import CS_PLUS_KEY
        self.seed(['Dranzer', 'Storm Spriggan', 'Storm Spriggan'])
        await DB.mutate_user(self.me.id, lambda p: p.update({CS_PLUS_KEY: True}))
        ctx = self.duplicate_context()
        blade = DB.get_beyblade('Storm Spriggan')
        async def confirm(view):
            view.sell_duplicate = True
        with patch.object(discord.ui.View, 'wait', confirm):
            await SpawnCog(None)._prompt_spawn_duplicate_sale(ctx, self.me, blade, blade['rarity'], self.ids[2])
        fresh = await DB.get_user(self.me.id)
        self.assertEqual(fresh['inventory'].count('Storm Spriggan'), 2)
        self.assertEqual(fresh['coins'], 100)
        self.assertFalse(any('view' in c.kwargs for c in ctx.send.call_args_list))

    async def test_duplicate_confirmation_skips_changed_current_payout(self):
        from cogs.spawn.spawn import SpawnCog
        self.seed(['Dranzer', 'Victory Valkyrie', 'Victory Valkyrie'])
        ctx = self.duplicate_context()
        rarity = DB.get_beyblade('Victory Valkyrie')['rarity']
        old = BEY_QUICKSELL_VALUE[rarity]
        change = patch.dict(BEY_QUICKSELL_VALUE, {rarity: old + 1})
        async def confirm(view):
            change.start()
            view.confirmed = True
        try:
            with patch.object(discord.ui.View, 'wait', confirm):
                await SpawnCog.duplicate_sell.callback(SpawnCog(None), ctx)
        finally:
            change.stop()
        fresh = await DB.get_user(self.me.id)
        self.assertEqual(fresh['inventory'].count('Victory Valkyrie'), 2)
        self.assertEqual(fresh['coins'], 100)

    async def test_duplicate_quote_rechecks_legacy_access_gained_during_confirmation(self):
        from cogs.spawn.spawn import SpawnCog
        from utils.corruption_progress import CS_PLUS_KEY
        self.seed(['Dranzer', 'Storm Spriggan', 'Storm Spriggan'])
        ctx = self.duplicate_context()
        async def confirm(view):
            await DB.mutate_user(self.me.id, lambda p: p.update({CS_PLUS_KEY: True}))
            view.confirmed = True
        with patch.object(discord.ui.View, 'wait', confirm):
            await SpawnCog.duplicate_sell.callback(SpawnCog(None), ctx)
        fresh = await DB.get_user(self.me.id)
        self.assertEqual(fresh['inventory'].count('Storm Spriggan'), 2)
        self.assertEqual(fresh['coins'], 100)

    async def test_spawn_sale_keeps_old_and_newer_copies_and_uses_exact_price(self):
        from cogs.spawn.spawn import SpawnCog
        self.seed(['Dranzer', 'Victory Valkyrie', 'Victory Valkyrie'])
        ctx = self.duplicate_context()
        blade = DB.get_beyblade('Victory Valkyrie')
        caught = self.ids[2]
        newer = DB.add_beyblade_instance_to_inventory(self.me.id, blade['name'])
        async def confirm(view):
            view.sell_duplicate = True
        with patch.object(discord.ui.View, 'wait', confirm):
            await SpawnCog(None)._prompt_spawn_duplicate_sale(ctx, self.me, blade, blade['rarity'], caught)
        fresh = await DB.get_user(self.me.id)
        self.assertEqual({e['instance_id'] for e in fresh['bey_instances']}, {self.ids[0], self.ids[1], newer})
        self.assertEqual(fresh['coins'], 100 + BEY_QUICKSELL_VALUE[blade['rarity']])

    async def test_booster_duplicate_prompt_uses_same_protected_species_policy(self):
        from cogs.economy import shop
        self.seed(['Dranzer', 'Void Longinus', 'Void Longinus', 'Victory Valkyrie', 'Victory Valkyrie'])
        ctx = self.duplicate_context()
        duplicates = {name: DB.get_beyblade(name) for name in ('Void Longinus', 'Victory Valkyrie')}
        extras = {self.ids[2]: 'Void Longinus', self.ids[4]: 'Victory Valkyrie'}
        async def confirm(view):
            view.sell_duplicates = True
        with patch.object(discord.ui.View, 'wait', confirm):
            await shop.BoosterCog(None)._handle_duplicate_sale_prompt(ctx, duplicates, {name: 1 for name in duplicates}, extras)
        self.assertNotIn('Void Longinus', ctx.send.call_args_list[0].args[0])
        fresh = await DB.get_user(self.me.id)
        self.assertEqual({e['instance_id'] for e in fresh['bey_instances']}, set(self.ids) - {self.ids[4]})
        self.assertEqual(fresh['coins'], 100 + BEY_QUICKSELL_VALUE[duplicates['Victory Valkyrie']['rarity']])

    async def test_manual_duplicatesell_preserves_favorite_fusion_and_deck_ids(self):
        from cogs.spawn.spawn import SpawnCog
        from utils.corruption_progress import begin_fusion, bey_id
        from utils.bey_deck import set_deck_slot
        self.seed(['Dranzer', 'Draciel F', 'Draciel F', 'Dranzer', 'Dranzer', 'Dranzer'])
        def protected(p):
            set_deck_slot(p, 1, instance_id=self.ids[1])
            begin_fusion(p, self.ids[3], bey_id(DB.get_beyblade('Dranzer')), now=0)
            F.set_favorite(p, self.ids[4], True)
        await DB.mutate_user(self.me.id, protected)
        ctx = self.duplicate_context()
        async def confirm(view):
            view.confirmed = True
        with patch.object(discord.ui.View, 'wait', confirm):
            await SpawnCog.duplicate_sell.callback(SpawnCog(None), ctx)
        fresh = await DB.get_user(self.me.id)
        self.assertEqual({e['instance_id'] for e in fresh['bey_instances']}, {self.ids[0], self.ids[1], self.ids[3], self.ids[4]})
        self.assertEqual(fresh['coins'], 100 + BEY_QUICKSELL_VALUE[DB.get_beyblade('Dranzer')['rarity']] + BEY_QUICKSELL_VALUE[DB.get_beyblade('Draciel F')['rarity']])
