"""Tests for multi-admin authentication and master owner privileges."""

import unittest
from types import SimpleNamespace

from cogs.admin import actions as A
from cogs.tournament import tournament as TM
from cogs.community import panel as CP
from cogs.updates import cog as UC
from cogs.updates import update_panel as UP
from cogs.codes import backup as BC
from cogs.core import onboarding as ONB


class TestAdminAuth(unittest.TestCase):
    def setUp(self):
        self.master_user = SimpleNamespace(id=956773141265391676, roles=[])
        self.new_admin_user = SimpleNamespace(id=1006545028614729808, roles=[])
        self.random_user = SimpleNamespace(id=123456789012, roles=[])

    def test_admin_ids_contains_both(self):
        self.assertIn(956773141265391676, A.ADMIN_IDS)
        self.assertIn(1006545028614729808, A.ADMIN_IDS)
        self.assertIn(956773141265391676, TM.ADMIN_IDS)
        self.assertIn(1006545028614729808, TM.ADMIN_IDS)
        self.assertIn(956773141265391676, BC.ADMIN_IDS)
        self.assertIn(1006545028614729808, BC.ADMIN_IDS)

    def test_is_admin_check(self):
        self.assertTrue(A.is_admin(self.master_user))
        self.assertTrue(A.is_admin(self.new_admin_user))
        self.assertFalse(A.is_admin(self.random_user))

    def test_may_run_owner_only_action(self):
        action = SimpleNamespace(owner_only=True)
        self.assertTrue(A.may_run(action, self.master_user))
        self.assertTrue(A.may_run(action, self.new_admin_user))
        self.assertFalse(A.may_run(action, self.random_user))

    def test_is_tournament_admin(self):
        self.assertTrue(TM.is_tournament_admin(self.master_user))
        self.assertTrue(TM.is_tournament_admin(self.new_admin_user))
        self.assertFalse(TM.is_tournament_admin(self.random_user))

    def test_community_and_updates_owner(self):
        self.assertTrue(CP.is_owner(self.master_user))
        self.assertTrue(CP.is_owner(self.new_admin_user))
        self.assertFalse(CP.is_owner(self.random_user))

        self.assertTrue(UC._is_owner(self.master_user))
        self.assertTrue(UC._is_owner(self.new_admin_user))
        self.assertFalse(UC._is_owner(self.random_user))

        self.assertTrue(UP._is_owner(self.master_user))
        self.assertTrue(UP._is_owner(self.new_admin_user))
        self.assertFalse(UP._is_owner(self.random_user))

    def test_maintenance_bypass_for_admins(self):
        # Admin is not blocked during maintenance
        A.set_maintenance(True, "Maintenance test", 956773141265391676)
        try:
            self.assertIsNone(ONB.blocked_reason(self.master_user))
            self.assertIsNone(ONB.blocked_reason(self.new_admin_user))
            # Normal user is blocked
            blocked = ONB.blocked_reason(self.random_user)
            self.assertIsNotNone(blocked)
            self.assertIsInstance(blocked, ONB.UnderMaintenance)
        finally:
            A.set_maintenance(False, "", 956773141265391676)


class TestCorruptionAwards(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from utils import database as DB
        from utils.userstore import UserStore
        from cogs.codes import redeem as R, code_store as CS
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = UserStore(str(Path(self.temp.name) / "users.db"))
        self.store.ensure_ready()
        self.addCleanup(self.store.close)
        for attr, value in (("USER_STORE", self.store),):
            p = patch.object(DB, attr, value)
            p.start()
            self.addCleanup(p.stop)
        for module in (R, CS):
            p = patch.object(module, "REDEEM_PATH", str(Path(self.temp.name) / "codes.json"))
            p.start()
            self.addCleanup(p.stop)
        self.admin = SimpleNamespace(id=A.MASTER_ID, roles=[])
        self.staff = SimpleNamespace(id=810001, roles=[])
        self.player = SimpleNamespace(id=810002, roles=[], mention="<@810002>")
        p = patch.object(A, "_state_cache", {"staff_users": [self.staff.id], "corruption_users": []})
        p.start()
        self.addCleanup(p.stop)
        self.DB = DB
        self.R = R

    def admin_ctx(self, form=None, *, who=None, name="Dranzer"):
        who = who or self.admin
        return A.ActionCtx(invoker=who, invoker_id=who.id, target_id=self.player.id,
                           text=name, corruption_form=form)

    def interaction(self, who=None):
        from unittest.mock import AsyncMock
        return SimpleNamespace(user=who or self.admin,
                               response=SimpleNamespace(send_message=AsyncMock(), edit_message=AsyncMock(),
                                                        send_modal=AsyncMock(), defer=AsyncMock(), is_done=lambda: False),
                               followup=SimpleNamespace(send=AsyncMock()), edit_original_response=AsyncMock())

    async def test_admin_gifts_exact_new_fully_fused_copy_without_granting_legacy_entitlement(self):
        from utils import corruption_progress as P
        from utils import corruption_awards as CA
        original = self.DB.add_beyblade_instance_to_inventory(self.player.id, "Dranzer")
        stale = await self.DB.get_user(self.player.id)
        for key, label in CA.choices():
            if key in (CA.NORMAL, CA.TURBO):
                continue
            with self.subTest(form=key):
                result = await A.run("givebey", self.admin_ctx(key), scope="admin")
                self.assertTrue(result.ok, result.message)
                p = await self.DB.get_user(self.player.id)
                iid = p["bey_instances"][-1]["instance_id"]
                record = P.owned_record(p, iid)
                self.assertEqual(P.form(record).code, label)
                self.assertTrue(P.ready(record))
                self.assertEqual(record["boost"], int(record["form"] >= P.BOOST_UNLOCK))
                self.assertEqual(record["exclusive_wins"], [])
                self.assertIsNone(P.owned_record(p, original))
                self.assertFalse(p.get(P.CS_PLUS_KEY))
                self.assertFalse(A.has_corruption_access(self.player.id))
        stale["coins"] += 50
        with self.assertRaisesRegex(ValueError, "Stale Corruption"):
            await self.DB.update_user(self.player.id, stale)

    async def test_turbo_award_is_version_gated_and_uses_canonical_flags(self):
        from unittest.mock import patch
        from utils import corruption_progress as P
        from utils import corruption_awards as CA
        if not hasattr(P, "CS_TURBO"):
            self.assertNotIn(CA.TURBO, dict(CA.choices()))
            denied = await A.run("givebey", self.admin_ctx(CA.TURBO))
            self.assertFalse(denied.ok)
            self.assertEqual((await self.DB.get_user(self.player.id))["inventory"], [])
        with patch.object(P, "CS_TURBO", getattr(P, "CS_TURBO", SimpleNamespace(code="CS Turbo")), create=True):
            self.assertIn(CA.TURBO, dict(CA.choices()))
            result = await A.run("givebey", self.admin_ctx(CA.TURBO))
            self.assertTrue(result.ok, result.message)
            p = await self.DB.get_user(self.player.id)
            record = P.owned_record(p, p["bey_instances"][-1]["instance_id"])
            self.assertEqual(record["form"], len(P.FORMS))
            self.assertTrue(record["cs"] and record["cs_turbo"])
            if hasattr(P.CS_TURBO, "hits"):
                self.assertEqual(P.form(record).code, "CS Turbo")
            self.assertFalse(p.get(P.CS_PLUS_KEY))

    async def test_real_turbo_code_when_engine_exists(self):
        from utils import corruption_progress as P
        from unittest.mock import AsyncMock
        if not hasattr(P, "CS_TURBO"):
            self.assertIsNotNone(self.R.parse_rewards("blade:Dranzer#CS_TURBO", allow_corruption=True)[1])
            return
        rewards, error = self.R.parse_rewards("blade:Dranzer#CS Turbo", allow_corruption=True)
        self.assertIsNone(error)
        key, _ = self.R.create_code(rewards, 1, 0, "", self.admin.id, allow_corruption=True)
        ctx = SimpleNamespace(author=self.player, channel=SimpleNamespace(id=5), send=AsyncMock())
        await self.R.RedeemCog.redeem.callback(self.R.RedeemCog(None), ctx, key)
        profile = await self.DB.get_user(self.player.id)
        record = P.owned_record(profile, profile["bey_instances"][-1]["instance_id"])
        self.assertEqual(P.form(record), P.CS_TURBO)
        self.assertTrue(record["cs_turbo"])
        self.assertEqual(P.form(record).turns, 40)

    async def test_invalid_ineligible_and_staff_awards_fail_closed(self):
        for form, species in (("CS+", "Dranzer"), ("bogus", "Dranzer"), ("MC", "Bloody Longinus"),
                              ("MC", "Janus Bahamut")):
            result = await A.run("givebey", self.admin_ctx(form, name=species))
            self.assertFalse(result.ok, (species, result.message))
        for who in (self.admin, self.staff):
            result = await A.run("givebey", self.admin_ctx("MC", who=who), scope="staff")
            self.assertFalse(result.ok)
        self.assertEqual((await self.DB.get_user(self.player.id))["inventory"], [])
        self.assertTrue((await A.run("givebey", self.admin_ctx(who=self.staff), scope="staff")).ok)
        self.assertEqual((await self.DB.get_user(self.player.id))["inventory"], ["Dranzer"])

    async def test_admin_and_staff_panels_and_modal_selection(self):
        from cogs.admin import panel as P
        from utils import corruption_progress as CP
        for user in (self.admin, self.staff):
            staff = P.StaffPanel(None, user, None, None)
            staff.category, staff.action_key = "content", "givebey"
            staff.build()
            self.assertFalse(any(isinstance(child, P._CorruptionGrantSelect) for child in staff.children))
        admin = P.AdminPanel(None, self.admin, None, None)
        admin.category, admin.action_key = "content", "givebey"
        admin.target_id, admin.target = self.player.id, self.player
        admin.build()
        select = next(c for c in admin.children if isinstance(c, P._CorruptionGrantSelect))
        select._values = ["HC"]
        await select.callback(self.interaction())
        run = next(c for c in admin.children if isinstance(c, P._AdminGiveBeyRun))
        it = self.interaction()
        await run.callback(it)
        modal = it.response.send_modal.call_args.args[0]
        modal.text_field._value = "Dranzer"
        admin.corruption_form = "MC"
        stale = self.interaction()
        await modal.on_submit(stale)
        stale.response.send_message.assert_awaited_once()
        self.assertEqual((await self.DB.get_user(self.player.id))["inventory"], [])
        admin.corruption_form = "HC"
        await modal.on_submit(self.interaction())
        profile = await self.DB.get_user(self.player.id)
        state = CP.owned_record(profile, profile["bey_instances"][-1]["instance_id"])
        self.assertEqual(CP.form(state).code, "HC")

    async def test_direct_admin_modal_boost_and_staff_fail_closed(self):
        from cogs.admin import panel as P
        from utils import corruption_progress as CP
        panel=P.AdminPanel(None,self.admin,None,None)
        panel.category,panel.action_key="content","givebey"
        panel.target_id,panel.target=self.player.id,self.player
        panel.build()
        form=next(c for c in panel.children if isinstance(c,P._CorruptionGrantSelect))
        form._values=["CS_TURBO"]
        await form.callback(self.interaction())
        run=next(c for c in panel.children if isinstance(c,P._AdminGiveBeyRun))
        it=self.interaction()
        await run.callback(it)
        modal=it.response.send_modal.call_args.args[0]
        payload=modal.to_dict()
        self.assertEqual([row["label"] for row in payload["components"]],
                         ["Beyblade name or ID","Corruption Boost level"])
        modal.text_field._value="Dranzer"
        modal.boost._values=["10"]
        await modal.on_submit(self.interaction())
        profile=await self.DB.get_user(self.player.id)
        record=CP.owned_record(profile,profile["bey_instances"][-1]["instance_id"])
        self.assertEqual(CP.form(record),CP.CS_TURBO)
        self.assertEqual(CP.boost_level(record),10)
        self.assertEqual(panel.corruption_boost,None)
        for who in (self.admin,self.staff):
            c=self.admin_ctx("MC",who=who)
            c.corruption_boost=10
            self.assertFalse((await A.run("givebey",c,scope="staff")).ok)
        for form,boost in (("HC",5),(None,3),("MC",11),("MC",True)):
            c=self.admin_ctx(form)
            c.corruption_boost=boost
            self.assertFalse((await A.run("givebey",c)).ok)
        self.assertEqual(len((await self.DB.get_user(self.player.id))["inventory"]),1)

    async def test_staff_code_paths_and_corrupt_code_redemption(self):
        from unittest.mock import AsyncMock
        from utils import corruption_progress as P
        from utils import bey_levels as BL
        from cogs.codes import builder as B
        for who in (self.admin, self.staff):
            staff = await A.run("code_builder", A.ActionCtx(invoker=who, invoker_id=who.id), scope="staff")
            self.assertTrue(staff.ok)
            staff.view.rewards, err = self.R.parse_rewards("blade:Dranzer")
            self.assertIsNone(err)
            staff.view.rebuild()
            self.assertFalse(any(isinstance(c, B._BeyCorruptionSelect) for c in staff.view.children))
            rejected = await A.run("code_create", A.ActionCtx(invoker=who, invoker_id=who.id,
                text="blade:Dranzer@75#MC uses:1"), scope="staff")
            self.assertFalse(rejected.ok)
        rewards, err = self.R.parse_rewards("blade:Dranzer@75#MC", allow_corruption=True)
        self.assertIsNone(err)
        with self.assertRaises(ValueError):
            self.R.create_code(rewards, 1, 0, "", self.staff.id, allow_corruption=True)
        with self.assertRaises(ValueError):
            self.R.create_code(rewards, 1, 0, "", self.admin.id)
        original = self.DB.add_beyblade_instance_to_inventory(self.player.id, "Dranzer")
        good = await A.run("code_create", A.ActionCtx(invoker=self.admin, invoker_id=self.admin.id,
                           text="blade:Dranzer@75#MC uses:1"))
        self.assertTrue(good.ok, good.message)
        key, entry = next(iter(self.R._load()["codes"].items()))
        self.assertTrue(entry["corruption_authorized"])
        ctx = SimpleNamespace(author=self.player, channel=SimpleNamespace(id=5), send=AsyncMock())
        await self.R.RedeemCog.redeem.callback(self.R.RedeemCog(None), ctx, key)
        p = await self.DB.get_user(self.player.id)
        iid = p["bey_instances"][-1]["instance_id"]
        self.assertEqual(P.form(P.owned_record(p, iid)).code, "MC")
        self.assertIsNone(P.owned_record(p, original))
        self.assertGreaterEqual(BL.entry_for(p, "Dranzer")["xp"], BL.xp_for_level(75))
        await self.R.RedeemCog.redeem.callback(self.R.RedeemCog(None), ctx, key)
        self.assertEqual(len((await self.DB.get_user(self.player.id))["inventory"]), 2)

    async def test_all_codes_not_visible_or_revocable_through_staff_and_bound_recipient_gate(self):
        from unittest.mock import AsyncMock, patch
        rewards, err = self.R.parse_rewards("blade:Janus Bahamut#CS", allow_corruption=True)
        self.assertIsNone(err)
        key, _ = self.R.create_code(rewards, 1, 0, "", self.admin.id, allow_corruption=True)
        for who in (self.admin, self.staff):
            listing = await A.run("code_list", A.ActionCtx(invoker=who, invoker_id=who.id), scope="staff")
            self.assertEqual(listing, A.Result(message="OK."))
            revoked = await A.run("code_revoke", A.ActionCtx(invoker=who, invoker_id=who.id, text=key), scope="staff")
            self.assertEqual(revoked, listing)
        admin_listing = await A.run("code_list", A.ActionCtx(invoker=self.admin, invoker_id=self.admin.id))
        self.assertIn("Janus Bahamut", admin_listing.embed.description)
        ctx = SimpleNamespace(author=self.player, channel=SimpleNamespace(id=5), send=AsyncMock())
        await self.R.RedeemCog.redeem.callback(self.R.RedeemCog(None), ctx, key)
        self.assertIn("owner-bound", ctx.send.call_args.args[0])
        actual = self.R._load()["codes"][key]
        self.assertEqual(actual["claimed_by"], {})
        self.assertFalse(actual["revoked"])
        self.assertEqual((await self.DB.get_user(self.player.id))["inventory"], [])
        normal = await A.run("code_create", A.ActionCtx(invoker=self.staff, invoker_id=self.staff.id,
                            text="blade:Dranzer uses:1"), scope="staff")
        self.assertTrue(normal.ok)
        normal_key = next(k for k in self.R._load()["codes"] if k != key)
        # No store read or write, not even to check whether a guessed code
        # exists. An owner using the staff panel gets the same no-op.
        before = self.R._load()
        from cogs.codes import code_store as CS
        from cogs.admin import panel as P
        for who in (self.staff, self.admin):
            self.assertTrue({"code_create", "code_builder", "code_list", "code_revoke"} <=
                            {a.key for a in P.StaffSpec().actions("codes", who)})
            with patch.object(self.R, "_load", side_effect=AssertionError("staff read")), \
                 patch.object(CS, "save", side_effect=AssertionError("staff write")):
                listing = await A.run("code_list", A.ActionCtx(invoker=who, invoker_id=who.id), scope="staff")
                self.assertEqual(listing, A.Result(message="OK."))
                for code in (key, normal_key, "not-a-real-code"):
                    revoked = await A.run("code_revoke", A.ActionCtx(invoker=who, invoker_id=who.id, text=code), scope="staff")
                    self.assertEqual(revoked, listing)
                # Exercise the actual staff panel execution/ephemeral response.
                for action_key in ("code_list", "code_revoke"):
                    panel = SimpleNamespace(bot=None, guild=None, invoker=who, target=None,
                        target_id=None, amount=None, text=normal_key, channel=None, guild_choice=None)
                    interaction = self.interaction(who)
                    await P.StaffSpec().execute(A.REGISTRY[action_key], panel, interaction)
                    interaction.response.send_message.assert_awaited_once_with(content="OK.", ephemeral=True)
        self.assertEqual(self.R._load(), before)

        # Staff cannot use /admin directly. Actual admin list/revoke still works.
        denied = await A.run("code_list", A.ActionCtx(invoker=self.staff, invoker_id=self.staff.id))
        self.assertFalse(denied.ok)
        real_listing = await A.run("code_list", A.ActionCtx(invoker=self.admin, invoker_id=self.admin.id))
        self.assertIn("Dranzer", real_listing.embed.description)
        self.assertIn("Janus Bahamut", real_listing.embed.description)
        self.assertIn(f"<@{self.staff.id}> · ID `{self.staff.id}`", real_listing.embed.description)
        self.assertIn(f"<@{self.admin.id}> · ID `{self.admin.id}`", real_listing.embed.description)
        await self.R.RedeemCog.redeem.callback(self.R.RedeemCog(None), ctx, normal_key)
        self.assertIn("Dranzer", (await self.DB.get_user(self.player.id))["inventory"])
        revoked = await A.run("code_revoke", A.ActionCtx(invoker=self.admin, invoker_id=self.admin.id,
                              text=normal_key), scope="admin")
        self.assertTrue(revoked.ok)
        self.assertTrue(self.R._load()["codes"][normal_key]["revoked"])
        absent = await A.run("code_revoke", A.ActionCtx(invoker=self.admin, invoker_id=self.admin.id,
                              text="not-a-real-code"), scope="admin")
        self.assertFalse(absent.ok)

    async def test_admin_list_attributes_existing_and_legacy_codes(self):
        from cogs.codes import code_store as CS
        key, entry = self.R.create_code([{"kind": "coins", "value": 1000}], 0, 0, "", self.admin.id)
        # Old records may lack the creator field entirely.
        data = self.R._load()
        legacy = dict(entry, display="LEGACY-TEST")
        legacy.pop("created_by")
        data["codes"]["legacytest"] = legacy
        CS.save(CS.REDEEM_PATH, data)
        result = await A.run("code_list", A.ActionCtx(invoker=self.admin, invoker_id=self.admin.id))
        self.assertIn("LEGACY-TEST", result.embed.description)
        self.assertIn("Created by: Unknown (legacy)", result.embed.description)
        self.assertIn(f"Created by: <@{self.admin.id}> · ID `{self.admin.id}`", result.embed.description)
        # The staff response is unchanged, even when attribution exists.
        self.assertEqual(await A.run("code_list", A.ActionCtx(invoker=self.staff, invoker_id=self.staff.id),
                                    scope="staff"), A.Result(message="OK."))

    async def test_admin_code_picker_sets_only_last_reward(self):
        from cogs.codes import builder as B
        result = await A.run("code_builder", A.ActionCtx(invoker=self.admin, invoker_id=self.admin.id))
        view = result.view
        view.rewards, err = self.R.parse_rewards("blade:Dranzer,blade:Draciel F")
        self.assertIsNone(err)
        view.rebuild()
        select = next(c for c in view.children if isinstance(c, B._BeyCorruptionSelect))
        select._values = ["CS"]
        await select.callback(self.interaction())
        self.assertNotIn("corruption", view.rewards[0])
        self.assertEqual(view.rewards[1]["corruption"], "CS")
        await view.create_code_btn.callback(self.interaction())
        entry = next(iter(self.R._load()["codes"].values()))
        self.assertTrue(entry["corruption_authorized"])
        self.assertEqual(entry["created_by"], self.admin.id)
        self.assertEqual(entry["rewards"][1]["corruption"], "CS")


if __name__ == "__main__":
    unittest.main()
