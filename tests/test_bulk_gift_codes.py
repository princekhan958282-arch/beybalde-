"""The admin picker, serialized Discord modal and 2,000-copy redemption path."""
import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from cogs.admin import actions as A, panel as AP
from cogs.codes import builder as B, code_store as CS, redeem as R
from utils import bey_levels as BL, database as DB, corruption_progress as CP
from utils.bey_components import _ledger
from utils.userstore import UserStore


class GiftCodeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = UserStore(str(Path(tmp.name) / "users.db"))
        self.store.ensure_ready()
        self.addCleanup(self.store.close)
        patches = [
            patch.object(DB, "USER_STORE", self.store),
            patch.object(A, "_state_cache", {"staff_users": [810001], "corruption_users": []}),
            patch.object(R, "REDEEM_PATH", str(Path(tmp.name) / "codes.json")),
            patch.object(CS, "REDEEM_PATH", str(Path(tmp.name) / "codes.json")),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.admin = SimpleNamespace(id=A.MASTER_ID, roles=[])
        self.staff = SimpleNamespace(id=810001, roles=[])
        self.player = SimpleNamespace(id=810002, roles=[], mention="<@810002>")
        self.ctx = SimpleNamespace(author=self.player, channel=SimpleNamespace(id=5), send=AsyncMock())

    def interaction(self, user=None):
        return SimpleNamespace(user=user or self.admin, response=SimpleNamespace(
            send_message=AsyncMock(), edit_message=AsyncMock(), send_modal=AsyncMock(),
            defer=AsyncMock(), is_done=lambda: False),
            edit_original_response=AsyncMock(), followup=SimpleNamespace(send=AsyncMock()))

    async def open_builder(self, user=None, scope="admin"):
        user = user or self.admin
        result = await A.run("code_builder", A.ActionCtx(invoker=user, invoker_id=user.id), scope=scope)
        self.assertTrue(result.ok)
        view = result.view
        reward_picker = next(c for c in view.children if isinstance(c, B.RewardKindSelect))
        reward_picker._values = ["blade"]
        it = self.interaction(user)
        await reward_picker.callback(it)
        return view, it.response.send_modal.call_args.args[0]

    async def redeem(self, key):
        return await R.RedeemCog.redeem.callback(R.RedeemCog(None), self.ctx, key)

    def mint(self, spec, uses=1):
        rewards, err = R.parse_rewards(spec, allow_corruption=True)
        self.assertIsNone(err)
        return R.create_code(rewards, uses, 0, "", self.admin.id, allow_corruption=True)[0]

    async def test_actual_admin_picker_modals_show_form_and_quantity(self):
        self.assertEqual(AP.AdminSpec().actions("codes", self.admin)[0].key, "code_builder")
        view, modal = await self.open_builder()
        initial = next(c for c in view.children if isinstance(c, B._BeyCorruptionSelect))
        self.assertTrue(initial.disabled)
        payload = modal.to_dict()
        self.assertEqual([x["label"] for x in payload["components"]],
                         ["Beyblade name or ID", "Bey level (1–100)", "Quantity (1–2000)", "Corruption level", "Corruption Boost level (FC+)"])
        opts = payload["components"][-2]["component"]["options"]
        self.assertEqual([x["value"] for x in payload["components"][-1]["component"]["options"]],
                         ["AUTO"] + [str(n) for n in range(1,11)])
        self.assertIn("CS_TURBO", [x["value"] for x in opts])
        modal.name._value = "Dranzer"
        modal.level._value = "75"
        modal.quantity._value = "20"
        modal.corruption._values = ["CS_TURBO"]
        modal.boost._values = ["10"]
        await modal.on_submit(self.interaction())
        expected, err = R.parse_rewards("blade:Dranzer@75#CS_TURBO~10*20", allow_corruption=True)
        self.assertIsNone(err)
        self.assertEqual(view.rewards, expected)
        self.assertIn("×20", view.embed().fields[0].value)
        self.assertIn("Boost Lv10 (+70%)", view.embed().fields[0].value)
        self.assertFalse(next(c for c in view.children if isinstance(c, B._BeyCorruptionSelect)).disabled)
        await view.create_code_btn.callback(self.interaction())
        self.assertEqual(len(R._load()["codes"]), 1)
        await view.create_code_btn.callback(self.interaction())
        self.assertEqual(len(R._load()["codes"]), 1)

    async def test_staff_and_role_only_cannot_access_admin_choices_or_bulk(self):
        for user in (self.staff, self.admin):
            view, modal = await self.open_builder(user, scope="staff")
            self.assertIsNone(modal.quantity)
            self.assertIsNone(modal.corruption)
            self.assertIsNone(modal.boost)
            self.assertFalse(any(isinstance(c, (B._BeyCorruptionSelect, B._BeyBoostSelect)) for c in view.children))
            self.assertNotIn("Corruption", str(modal.to_dict()))
            for spec in ("blade:Dranzer*20", "blade:Dranzer#MC*20", "blade:Dranzer#MC~10"):
                result = await A.run("code_create", A.ActionCtx(invoker=user, invoker_id=user.id, text=spec), scope="staff")
                self.assertFalse(result.ok)
        role_user = SimpleNamespace(id=810009, roles=[SimpleNamespace(name=A.ADMIN_ROLE)])
        result = await A.run("code_builder", A.ActionCtx(invoker=role_user, invoker_id=role_user.id))
        self.assertFalse(result.ok)
        rewards, _ = R.parse_rewards("blade:Dranzer*10", allow_corruption=True)
        with self.assertRaises(ValueError):
            R.create_code(rewards, 1, 0, "", self.staff.id, allow_corruption=True)

    async def test_new_burst_blader_gifts_admin_only(self):
        from cogs.avatar import avatar_engine
        cards = [c for c in avatar_engine.get_all_avatars() if c.get("burst_season") in (1, 2, 3)]
        self.assertEqual(len(cards),45)
        for card in cards:
            spec = f"avatar:{card['id']}@5#8"
            self.assertIsNotNone(R.parse_rewards(spec, max_rarity="Ultimate")[1])
            self.assertIsNotNone(R.parse_rewards(spec, allow_new_blader_gifts=True,max_rarity="Ultimate")[1])
            result, err = R.parse_rewards(spec,allow_new_blader_gifts=True)
            self.assertIsNone(err,card['name'])
            self.assertEqual(result[0]['value'],card['id'])
        # Admin-only option is not shown by /staff, even when opened by an owner.
        for user,scope,allowed in ((self.admin,"admin",True),(self.staff,"staff",False),(self.admin,"staff",False)):
            result=await A.run("code_builder",A.ActionCtx(invoker=user,invoker_id=user.id),scope=scope)
            self.assertTrue(result.ok)
            view=result.view
            picker=next(c for c in view.children if isinstance(c,B.RewardKindSelect))
            self.assertEqual(any("Burst Blader" in opt.label for opt in picker.options),allowed)
            picker._values=["avatar"]
            it=self.interaction(user)
            await picker.callback(it)
            modal=it.response.send_modal.call_args.args[0]
            modal.name._value="Phi (Upgraded)"
            modal.level._value="5"
            modal.stars._value="8"
            it=self.interaction(user)
            await modal.on_submit(it)
            if allowed:
                self.assertEqual(view.rewards[0]['value'],'avatar_s321')
                await view.create_code_btn.callback(self.interaction(user))
                self.assertEqual(len(R._load()['codes']),1)
            else:
                self.assertEqual(view.rewards,[])
                self.assertIn("/admin",it.response.send_message.call_args.args[0])
            text_res=await A.run("code_create",A.ActionCtx(invoker=user,invoker_id=user.id,text="avatar:Shu Kurenai (Turbo)@5#8 uses:1"),scope=scope)
            self.assertEqual(text_res.ok,allowed)
        self.assertEqual(len(R._load()['codes']),2)
        # Minting already prepared reward objects cannot bypass owner/scope.
        rewards,_=R.parse_rewards("avatar:Phi (Upgraded)@5#8",allow_new_blader_gifts=True)
        for user,flag in ((self.staff,True),(self.admin,False)):
            with self.assertRaisesRegex(ValueError,"only through /admin"):
                R.create_code(rewards,1,0,"",user.id,allow_new_blader_gifts=flag)
        old,err=R.parse_rewards("avatar:Shu Kurenai@5#8",max_rarity="Ultimate")
        self.assertIsNone(err)
        self.assertEqual(old[0]['value'],'avatar_s108')
        # Player redemption and keep still grant the exact variant and requested progress.
        key=next(key for key,entry in R._load()['codes'].items() if entry['rewards'][0]['value']=='avatar_s321')
        await self.redeem(key)
        profile=await DB.get_user(self.player.id)
        from cogs.avatar import avatar_rewards as AR, avatar_progress as AP, avatar_collection as AC
        pending=next(r for r in profile['avatar_rewards'].values() if r['avatar_id']=='avatar_s321')
        await DB.mutate_user(self.player.id,lambda p: AR.decide(p,pending['id'],'keep'))
        profile=await DB.get_user(self.player.id)
        self.assertIn('avatar_s321',profile['avatar_inventory'])
        self.assertEqual(AP.card_level(profile,'avatar_s321'),5)
        self.assertEqual(AC.stars(profile,'avatar_s321'),8)
        self.assertNotIn('avatar_s304',profile['avatar_inventory'])

    async def test_boost_levels_validation_and_legacy_defaults(self):
        from utils import corruption_awards as CA
        for form in ("FC","EC","MC","CS","CS_TURBO"):
            for level in (1,5,10):
                parsed,err=R.parse_rewards(f"blade:Dranzer#{form}~{level}",allow_corruption=True)
                self.assertIsNone(err)
                self.assertEqual(parsed[0]["corruption_boost"],level)
                self.assertIn(CA.boost_label(level),R.describe(parsed))
            self.assertEqual(CA.validate_boost(form),1)
        for form in ("NORMAL","C","AC","HC","DC"):
            self.assertEqual(CA.validate_boost(form),0)
            self.assertIsNotNone(R.parse_rewards(f"blade:Dranzer#{form}~1",allow_corruption=True)[1])
        for spec in ("blade:Dranzer#MC~0","blade:Dranzer#MC~11","blade:Dranzer#MC~-1",
                     "blade:Dranzer#MC~1.5","blade:Dranzer#MC~","blade:Dranzer~5",
                     "blade:Bloody Longinus#MC~10","blade:Dranzer#MC~" + "9"*6000):
            self.assertIsNotNone(R.parse_rewards(spec,allow_corruption=True)[1])
        original=DB.add_beyblade_instance_to_inventory(self.player.id,"Dranzer")
        legacy=self.mint("blade:Dranzer#FC")
        await self.redeem(legacy)
        explicit=self.mint("blade:Dranzer#FC~8")
        await self.redeem(explicit)
        p=await DB.get_user(self.player.id)
        self.assertIsNone(CP.owned_record(p,original))
        self.assertEqual([CP.boost_level(CP.owned_record(p,x["instance_id"])) for x in p["bey_instances"][1:]],[1,8])

    async def test_admin_advanced_code_boost_is_preserved_on_redeem(self):
        result=await A.run("code_create", A.ActionCtx(invoker=self.admin, invoker_id=self.admin.id,
            text="blade:Dranzer@75#MC~7*3 uses:1"),scope="admin")
        self.assertTrue(result.ok,result.message)
        key,entry=next(iter(R._load()["codes"].items()))
        self.assertEqual(entry["rewards"][0]["corruption_boost"],7)
        self.assertEqual(entry["rewards"][0]["quantity"],3)
        await self.redeem(key)
        profile=await DB.get_user(self.player.id)
        self.assertEqual(len(profile["bey_instances"]),3)
        for bey in profile["bey_instances"]:
            record=CP.owned_record(profile,bey["instance_id"])
            self.assertEqual(CP.form(record).code,"MC")
            self.assertEqual(CP.boost_level(record),7)
        self.assertIn("Boost Lv7",str(self.ctx.send.call_args.kwargs["embed"].to_dict()))

    async def test_boost_edit_form_change_clears_invalid_value(self):
        view,modal=await self.open_builder()
        modal.name._value="Dranzer"
        modal.level._value="1"
        modal.quantity._value="1"
        modal.corruption._values=["MC"]
        modal.boost._values=["7"]
        await modal.on_submit(self.interaction())
        self.assertEqual(view.rewards[0]["corruption_boost"],7)
        boost=next(c for c in view.children if isinstance(c,B._BeyBoostSelect))
        boost._values=["10"]
        await boost.callback(self.interaction())
        self.assertEqual(view.rewards[0]["corruption_boost"],10)
        form=next(c for c in view.children if isinstance(c,B._BeyCorruptionSelect))
        form._values=["HC"]
        await form.callback(self.interaction())
        self.assertNotIn("corruption_boost", view.rewards[0])
        self.assertTrue(next(c for c in view.children if isinstance(c,B._BeyBoostSelect)).disabled)
        await boost.callback(self.interaction())
        self.assertNotIn("corruption_boost", view.rewards[0])
        view2,modal2=await self.open_builder()
        modal2.name._value="Dranzer"
        modal2.level._value="1"
        modal2.quantity._value="1"
        modal2.corruption._values=["DC"]
        modal2.boost._values=["6"]
        it=self.interaction()
        await modal2.on_submit(it)
        self.assertEqual(view2.rewards,[])
        self.assertIn("locked",it.response.send_message.call_args.args[0].lower())

    async def test_boost_cannot_be_forged_or_consume_invalid_code(self):
        prepared=[{"kind":"blade","value":"Dranzer","corruption":"MC","corruption_boost":10}]
        for who,allow in ((self.staff,True),(self.admin,False)):
            with self.assertRaises(ValueError):
                R.create_code(prepared,1,0,"",who.id,allow_corruption=allow)
        for reward in ({"kind":"coins","value":100,"corruption_boost":10},
                       {"kind":"blade","value":"Dranzer","corruption_boost":10},
                       {"kind":"blade","value":"Dranzer","corruption":"MC","corruption_boost":None},
                       {"kind":"blade","value":"Dranzer","corruption":"MC","corruption_boost":True}):
            with self.assertRaises(ValueError):
                R.create_code([reward],1,0,"",self.admin.id,allow_corruption=True)
        key=self.mint("blade:Dranzer#MC~10")
        data=R._load()
        data["codes"][key]["rewards"][0]["corruption_boost"]=99
        CS.save(CS.REDEEM_PATH,data)
        await self.redeem(key)
        self.assertIn("level must be",self.ctx.send.call_args.args[0])
        self.assertEqual(R._load()["codes"][key]["claimed_by"],{})
        self.assertEqual((await DB.get_user(self.player.id))["inventory"],[])

    async def test_quantity_validation_and_modal_total_limit(self):
        for spec in ("blade:Dranzer*0", "blade:Dranzer*-1", "blade:Dranzer*2001",
                     "blade:Dranzer*" + "9" * 6000, "blade:Dranzer*1001,blade:Draciel F*1000"):
            self.assertIsNotNone(R.parse_rewards(spec, allow_corruption=True)[1], spec[:80])
        self.assertIsNotNone(R.parse_rewards("blade:Bloody Longinus#MC*2", allow_corruption=True)[1])
        view, modal = await self.open_builder()
        view.rewards, _ = R.parse_rewards("blade:Dranzer*1999", allow_corruption=True)
        modal.name._value = "Dranzer"
        modal.level._value = "1"
        modal.quantity._value = "2"
        it = self.interaction()
        await modal.on_submit(it)
        self.assertIn("2,000", it.response.send_message.call_args.args[0])
        self.assertEqual(len(view.rewards), 1)

    async def test_real_2000_corrupted_beys_and_existing_instance_preserved(self):
        original = DB.add_beyblade_instance_to_inventory(self.player.id, "Dranzer")
        await DB.mutate_user(self.player.id, lambda p: p.__setitem__("inventory_slots_bought", 1800))
        stale = await DB.get_user(self.player.id)
        key = self.mint("blade:Dranzer@100#MC~10*2000")
        started = time.monotonic()
        await self.redeem(key)
        elapsed = time.monotonic() - started
        profile = await DB.get_user(self.player.id)
        self.assertEqual(len(profile["inventory"]), 2001)
        self.assertEqual(len(profile[CP.KEY]), 2000)
        self.assertTrue(all(CP.boost_level(record)==10 for record in profile[CP.KEY].values()))
        self.assertIsNone(CP.owned_record(profile, original))
        self.assertEqual(len({e["instance_id"] for e in profile["bey_instances"]}), 2001)
        self.assertEqual(len(_ledger(profile)), 4002)
        self.assertEqual({CP.form(r).code for r in profile[CP.KEY].values()}, {"MC"})
        self.assertTrue(all(CP.ready(r) for r in profile[CP.KEY].values()))
        self.assertEqual(BL.level_from_xp(BL.entry_for(profile, "Dranzer")["xp"]), 100)
        self.assertIn("×2,000", self.ctx.send.call_args.kwargs["embed"].description)
        self.assertIn(str(self.player.id), R._load()["codes"][key]["claimed_by"])
        with self.assertRaisesRegex(ValueError, "Stale shop rewards"):
            await DB.update_user(self.player.id, stale)
        await self.redeem(key)
        self.assertEqual(len((await DB.get_user(self.player.id))["inventory"]), 2001)
        print(f"2,000 physical MC Beys, full redeem: {elapsed:.3f}s")

    async def test_capacity_refusal_no_coins_or_beys_no_claim_then_retry(self):
        await DB.mutate_user(self.player.id, lambda p: p.update(
            inventory=["Dranzer"] * 199, active_beyblade="Dranzer", coins=100))
        key = self.mint("coins:500,blade:Dranzer*2,blade:Draciel F#CS*2")
        await self.redeem(key)
        self.assertIn("free Bey slots", self.ctx.send.call_args.args[0])
        self.assertEqual(R._load()["codes"][key]["claimed_by"], {})
        profile = await DB.get_user(self.player.id)
        self.assertEqual(len(profile["inventory"]), 199)
        self.assertEqual(profile["coins"], 100)
        await DB.mutate_user(self.player.id, lambda p: p.__setitem__("inventory_slots_bought", 5))
        await asyncio.gather(self.redeem(key), self.redeem(key))
        profile = await DB.get_user(self.player.id)
        self.assertEqual(len(profile["inventory"]), 203)
        self.assertEqual(profile["coins"], 600)
        self.assertEqual(len(profile[CP.KEY]), 2)
        self.assertEqual(len(R._load()["codes"][key]["claimed_by"]), 1)
        self.assertEqual(profile["inventory"][-4:], ["Dranzer", "Dranzer", "Draciel F", "Draciel F"])

    async def test_bulk_normal_2000(self):
        await DB.mutate_user(self.player.id, lambda p: p.__setitem__("inventory_slots_bought", 1800))
        key = self.mint("blade:Dranzer*2000")
        await self.redeem(key)
        p = await DB.get_user(self.player.id)
        self.assertEqual(len(p["inventory"]), 2000)
        self.assertEqual(len(_ledger(p)), 4000)
        self.assertFalse(p.get(CP.KEY))


if __name__ == "__main__":
    unittest.main()
