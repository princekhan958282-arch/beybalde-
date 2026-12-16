"""Automated tests for Owner-only Staff access, /staff panel, Ultimate cap, and excluded options."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def _install_temp_admin_state(tmp_path, monkeypatch):
    from cogs.admin import actions as A
    monkeypatch.setattr(A, "STATE_PATH", str(tmp_path / "admin_state.json"))
    A.reload_state()
    return A


def test_staff_access_is_owner_granted_only_and_migrates_legacy(tmp_path, monkeypatch):
    state_file = tmp_path / "admin_state.json"
    state_file.write_text(json.dumps({"developer_users": [9004]}), encoding="utf-8")
    A = _install_temp_admin_state(tmp_path, monkeypatch)
    try:
        owner = SimpleNamespace(id=A.MASTER_ID, roles=[])
        co_owner = SimpleNamespace(id=1006545028614729808, roles=[])
        spoofed_role = SimpleNamespace(id=9001, roles=[SimpleNamespace(name="Staff")])
        t_admin = SimpleNamespace(id=9002, roles=[SimpleNamespace(name=A.ADMIN_ROLE)])
        plain_user = SimpleNamespace(id=9003, roles=[])
        migrated_user = SimpleNamespace(id=9004, roles=[])

        assert A.is_master(owner) is True
        assert A.is_master(co_owner) is False
        assert A.is_master(spoofed_role) is False
        assert A.is_staff(owner) is True
        assert A.is_staff(migrated_user) is True
        assert A.staff_users() == [9004]
        # Discord role name alone NEVER grants Staff access
        assert A.is_staff(spoofed_role) is False
        assert A.is_staff(t_admin) is False
        assert A.is_staff(plain_user) is False
        assert A.is_staff(None) is False

        # Strictly MASTER_ID only can run staff_manage / staff_grant / staff_revoke / staff_list
        for key in ("staff_manage", "staff_grant", "staff_revoke", "staff_list"):
            assert A.may_run(A.REGISTRY[key], owner) is True
            assert A.may_run(A.REGISTRY[key], co_owner) is False
            assert A.may_run(A.REGISTRY[key], t_admin) is False
            assert A.may_run(A.REGISTRY[key], spoofed_role) is False
            assert A.may_run_staff(A.REGISTRY[key], co_owner) is False

        async def scenario():
            for denied in (co_owner, t_admin, spoofed_role):
                refused = await A.run(
                    "staff_grant",
                    A.ActionCtx(invoker=denied, invoker_id=denied.id, target_id=plain_user.id),
                )
                assert refused.ok is False

            granted = await A.run(
                "staff_grant",
                A.ActionCtx(invoker=owner, invoker_id=owner.id, target_id=plain_user.id),
            )
            assert granted.ok is True
            assert A.is_staff(plain_user) is True
            assert A.is_admin(plain_user) is False
            assert A.staff_users() == [9003, 9004]

            listed = await A.run("staff_list", A.ActionCtx(invoker=owner, invoker_id=owner.id))
            assert listed.ok is True
            assert str(plain_user.id) in (listed.embed.description or "")

            revoked = await A.run(
                "staff_revoke",
                A.ActionCtx(invoker=owner, invoker_id=owner.id, target_id=plain_user.id),
            )
            assert revoked.ok is True
            assert A.is_staff(plain_user) is False
            assert A.staff_users() == [9004]

        asyncio.run(scenario())
    finally:
        A.reload_state()


def test_staff_panel_categories_command_gate_and_exclusions(tmp_path, monkeypatch):
    A = _install_temp_admin_state(tmp_path, monkeypatch)
    from cogs.admin import panel as P

    try:
        staff_user = SimpleNamespace(id=9101, roles=[])
        t_admin = SimpleNamespace(id=9102, roles=[SimpleNamespace(name=A.ADMIN_ROLE)])
        spoofed_role = SimpleNamespace(id=9103, roles=[SimpleNamespace(name="Staff")])
        owner = SimpleNamespace(id=A.MASTER_ID, roles=[])
        A.grant_staff_access(staff_user.id)

        cats = [c[0] for c in A.categories_for(staff_user, scope="staff")]
        assert set(cats) == {"content", "players", "tournament", "codes", "announce"}
        assert "economy" not in cats
        assert "audit" not in cats
        assert "system" not in cats
        assert "ranked" not in cats

        player_keys = {a.key for a in A.actions_in("players", staff_user, scope="staff")}
        assert {"inspect", "find", "setrank", "ban", "unban", "banlist"} <= player_keys
        assert "resetplayer" not in player_keys
        assert "staff_grant" not in player_keys

        # Excluded system options must NOT appear in /staff even for the Owner,
        # while remaining available in /admin.
        excluded = {
            "reload",
            "version",
            "updatecheck",
            "errors",
            "backups",
            "backup_now",
            "corruption_grant",
            "corruption_revoke",
            "corruption_list",
        }
        owner_staff_sys = {a.key for a in A.actions_in("system", owner, scope="staff")}
        owner_admin_sys = {a.key for a in A.actions_in("system", owner, scope="admin")}
        assert owner_staff_sys.isdisjoint(excluded)
        assert excluded <= owner_admin_sys

        async def scenario():
            # Excluded options are refused via scope="staff" even for Owner
            for key in excluded:
                res_ex = await A.run(
                    key,
                    A.ActionCtx(invoker=owner, invoker_id=owner.id, target_id=123),
                    scope="staff",
                )
                assert res_ex.ok is False, f"{key} should be refused in /staff"

            # Owner-only actions refused when invoked via staff scope
            res = await A.run("resetplayer", A.ActionCtx(invoker=staff_user, target_id=123), scope="staff")
            assert res.ok is False

            res_eco = await A.run("givecoins", A.ActionCtx(invoker=staff_user, target_id=123, amount=100), scope="staff")
            assert res_eco.ok is False

            res_sg = await A.run("staff_grant", A.ActionCtx(invoker=staff_user, target_id=123), scope="staff")
            assert res_sg.ok is False

            staff_panel = P.StaffPanel(None, staff_user, None, None)
            assert staff_panel.spec.title == "🛠️  Staff"
            assert staff_panel.spec.may_open(staff_user) is True
            assert staff_panel.spec.may_open(t_admin) is False
            assert staff_panel.spec.may_open(spoofed_role) is False
            assert staff_panel.spec.may_open(owner) is True
            assert "up to Ultimate tier" in staff_panel.spec.intro(staff_panel)

            cog = P.AdminCog(MagicMock())
            assert hasattr(cog, "staff")
            assert not hasattr(cog, "developer")
            assert hasattr(cog, "staffrole")
            assert not hasattr(cog, "devrole")

            for denied_user in (t_admin, spoofed_role):
                denied_inter = SimpleNamespace(
                    user=denied_user,
                    guild=None,
                    channel=None,
                    response=SimpleNamespace(send_message=AsyncMock()),
                )
                await cog.staff.callback(cog, denied_inter)
                denied_inter.response.send_message.assert_awaited_once_with("Not authorized.", ephemeral=True)

            ok_inter = SimpleNamespace(
                user=staff_user,
                guild=None,
                channel=None,
                response=SimpleNamespace(send_message=AsyncMock()),
            )
            await cog.staff.callback(cog, ok_inter)
            ok_inter.response.send_message.assert_awaited_once()
            assert isinstance(ok_inter.response.send_message.call_args.kwargs["view"], P.StaffPanel)

            # Prefix ;admin staff and ;staffrole work strictly for MASTER_ID and ignore co-owner/admins
            co_owner = SimpleNamespace(id=1006545028614729808, roles=[])
            for denied_ctx_user in (co_owner, t_admin, spoofed_role):
                silent_ctx = SimpleNamespace(author=denied_ctx_user, guild=None, send=AsyncMock())
                await cog.admin_staff.callback(cog, silent_ctx, "add", "9999")
                await cog.staffrole.callback(cog, silent_ctx, "add", "9999")
                silent_ctx.send.assert_not_awaited()
            assert 9999 not in A.staff_users()

            owner_ctx = SimpleNamespace(author=owner, guild=None, send=AsyncMock())
            await cog.admin_staff.callback(cog, owner_ctx, "add", "9999")
            owner_ctx.send.assert_awaited_once()
            assert 9999 in A.staff_users()

            owner_rm_ctx = SimpleNamespace(author=owner, guild=None, send=AsyncMock())
            await cog.admin_staff.callback(cog, owner_rm_ctx, "remove", "9999")
            owner_rm_ctx.send.assert_awaited_once()
            assert 9999 not in A.staff_users()

            owner_role_ctx = SimpleNamespace(author=owner, guild=None, send=AsyncMock())
            await cog.staffrole.callback(cog, owner_role_ctx, "add", "9999")
            owner_role_ctx.send.assert_awaited_once()
            assert 9999 in A.staff_users()

            # /admin -> Players -> Manage Staff view (Master-only)
            res_mgr = await A.run("staff_manage", A.ActionCtx(invoker=owner, invoker_id=owner.id))
            assert res_mgr.ok is True
            mgr = res_mgr.view
            assert isinstance(mgr, P.StaffManageView)

            for denied in (co_owner, t_admin, spoofed_role):
                bad_btn_inter = SimpleNamespace(
                    user=denied,
                    response=SimpleNamespace(send_message=AsyncMock()),
                )
                assert await mgr.interaction_check(bad_btn_inter) is False
                bad_btn_inter.response.send_message.assert_awaited_once()

            ok_btn_inter = SimpleNamespace(
                user=owner,
                response=SimpleNamespace(edit_message=AsyncMock(), send_message=AsyncMock()),
            )
            assert await mgr.interaction_check(ok_btn_inter) is True
            mgr.selected_id = 8888
            await mgr.add_staff.callback(ok_btn_inter)
            assert 8888 in A.staff_users()
            await mgr.remove_staff.callback(ok_btn_inter)
            assert 8888 not in A.staff_users()

        asyncio.run(scenario())
    finally:
        A.reload_state()


def test_parse_rewards_and_builder_up_to_ultimate(tmp_path, monkeypatch):
    A = _install_temp_admin_state(tmp_path, monkeypatch)
    from cogs.codes import builder as B
    from cogs.codes import code_store as CS
    from cogs.codes import redeem as R

    try:
        # Allowed up to Ultimate
        for spec in (
            "coins:5000",
            "casino:1000",
            "premium:pro",
            "blade:Ultimate Valkyrie@50",
            "avatar:Shadow Ninja@2#3",
            "bitbeast:Wonder Valkyrie@1#1",
        ):
            rewards, err = R.parse_rewards(spec, max_rarity="Ultimate")
            assert err is None, f"{spec} unexpectedly failed: {err}"
            assert rewards

        # Blocked above Ultimate or owner-bound (Exclusive / Boss Fighter / MLBB / bossbey / owner_ids)
        for blocked in (
            "blade:Shadow Dragon King",
            "blade:Epsilon",
            "blade:Janus Bahamut",
            "blade:Heaven's Ring",
            "avatar:Omega Prime",
            "avatar:Argus",
            "bossbey:Argus",
        ):
            rewards, err = R.parse_rewards(blocked, max_rarity="Ultimate")
            assert rewards is None, f"{blocked} should have been blocked"
            assert err is not None

        # Owner / uncapped mode still allows Exclusive, owner-bound, & bossbey
        for uncapped in ("blade:Shadow Dragon King", "blade:Janus Bahamut", "avatar:Omega Prime", "avatar:Argus", "bossbey:Argus"):
            rewards, err = R.parse_rewards(uncapped, max_rarity=None)
            assert err is None, f"{uncapped} should succeed without cap: {err}"

        # CodeBuilderView hides Boss bey option when max_rarity='Ultimate' and enforces cap on modals
        async def ui_scenario():
            staff_user = SimpleNamespace(id=9201, roles=[])
            A.grant_staff_access(staff_user.id)
            view = B.CodeBuilderView(None, staff_user.id, max_rarity="Ultimate")
            select = [c for c in view.children if isinstance(c, B.RewardKindSelect)][0]
            values = {o.value for o in select.options}
            assert "bossbey" not in values
            assert {"coins", "blade", "avatar", "bitbeast"} <= values
            assert "Ultimate" in (view.embed().description or "")

            good_inter = SimpleNamespace(user=staff_user, response=SimpleNamespace(send_message=AsyncMock()))
            assert await view.guard(good_inter) is True

            # Modal rejects Exclusive & owner-bound blades for Staff
            modal = B._AddModal(view, "blade", "Add Beyblade", "Beyblade name")
            for forbidden in ("Shadow Dragon King", "Janus Bahamut"):
                modal.field._value = forbidden
                bad_inter = SimpleNamespace(user=staff_user, response=SimpleNamespace(send_message=AsyncMock()))
                await modal.on_submit(bad_inter)
                bad_inter.response.send_message.assert_awaited_once()
                assert view.rewards == []

            # Modal accepts Ultimate blade for Staff and creates code cleanly
            modal.field._value = "Ultimate Valkyrie"
            ok_inter = SimpleNamespace(
                user=staff_user,
                response=SimpleNamespace(is_done=lambda: False, edit_message=AsyncMock(), send_message=AsyncMock()),
            )
            await modal.on_submit(ok_inter)
            assert len(view.rewards) == 1
            assert view.rewards[0]["value"] == "Ultimate Valkyrie"

            redeem_file = str(tmp_path / "redeem_codes.json")
            with patch.object(R, "REDEEM_PATH", redeem_file), patch.object(CS, "REDEEM_PATH", redeem_file):
                create_inter = SimpleNamespace(
                    user=staff_user,
                    response=SimpleNamespace(is_done=lambda: False, edit_message=AsyncMock(), send_message=AsyncMock()),
                )
                await view.create_code_btn.callback(create_inter)
                create_inter.response.edit_message.assert_awaited_once()

        asyncio.run(ui_scenario())
    finally:
        A.reload_state()


def test_staff_actions_enforce_ultimate_cap_and_staff_ban_guard(tmp_path, monkeypatch):
    A = _install_temp_admin_state(tmp_path, monkeypatch)
    from utils import database as DB
    from utils.userstore import UserStore
    from cogs.codes import code_store as CS
    from cogs.codes import redeem as R

    store = UserStore(str(tmp_path / "staff_action_test.db"))
    store.ensure_ready()
    old_store = DB.USER_STORE
    DB.USER_STORE = store
    try:
        staff_user = SimpleNamespace(id=9301, roles=[])
        other_staff = SimpleNamespace(id=9302, roles=[])
        t_admin = SimpleNamespace(id=9303, roles=[SimpleNamespace(name=A.ADMIN_ROLE)])
        plain_player = SimpleNamespace(id=777111, roles=[])
        owner = SimpleNamespace(id=A.MASTER_ID, roles=[])

        A.grant_staff_access(staff_user.id)
        A.grant_staff_access(other_staff.id)
        redeem_file = str(tmp_path / "redeem_codes.json")

        async def scenario():
            with patch.object(R, "REDEEM_PATH", redeem_file), patch.object(CS, "REDEEM_PATH", redeem_file):
                res_ok = await A.run(
                    "code_create",
                    A.ActionCtx(invoker=staff_user, invoker_id=staff_user.id, text="blade:Ultimate Valkyrie uses:5"),
                    scope="staff",
                )
                assert res_ok.ok is True

                for bad_spec in ("blade:Shadow Dragon King uses:5", "blade:Janus Bahamut uses:5"):
                    res_blocked = await A.run(
                        "code_create",
                        A.ActionCtx(invoker=staff_user, invoker_id=staff_user.id, text=bad_spec),
                        scope="staff",
                    )
                    assert res_blocked.ok is False

                res_owner = await A.run(
                    "code_create",
                    A.ActionCtx(invoker=owner, invoker_id=owner.id, text="blade:Shadow Dragon King uses:1"),
                    scope="staff",
                )
                assert res_owner.ok is True

            # givebey / giveavatar capped at Ultimate and non-owner-bound
            r_bey_ok = await A.run(
                "givebey",
                A.ActionCtx(invoker=staff_user, invoker_id=staff_user.id, target_id=plain_player.id, text="Ultimate Valkyrie"),
                scope="staff",
            )
            assert r_bey_ok.ok is True

            for bad_bey in ("Shadow Dragon King", "Janus Bahamut"):
                r_bey_bad = await A.run(
                    "givebey",
                    A.ActionCtx(invoker=staff_user, invoker_id=staff_user.id, target_id=plain_player.id, text=bad_bey),
                    scope="staff",
                )
                assert r_bey_bad.ok is False

            r_av_ok = await A.run(
                "giveavatar",
                A.ActionCtx(invoker=staff_user, invoker_id=staff_user.id, target_id=plain_player.id, text="Shadow Ninja"),
                scope="staff",
            )
            assert r_av_ok.ok is True

            r_av_bad = await A.run(
                "giveavatar",
                A.ActionCtx(invoker=staff_user, invoker_id=staff_user.id, target_id=plain_player.id, text="Omega Prime"),
                scope="staff",
            )
            assert r_av_bad.ok is False

            # spawn allows normal, blocks Exclusive
            fake_spawn_cog = SimpleNamespace(_do_spawn=AsyncMock())
            fake_bot = SimpleNamespace(get_cog=lambda name: fake_spawn_cog if name == "SpawnCog" else None)
            fake_ch = SimpleNamespace(mention="#spawn")

            r_sp_ok = await A.run(
                "spawn",
                A.ActionCtx(bot=fake_bot, invoker=staff_user, invoker_id=staff_user.id, channel=fake_ch),
                scope="staff",
            )
            assert r_sp_ok.ok is True
            fake_spawn_cog._do_spawn.assert_awaited_once_with(fake_ch, exclusive_only=False)

            r_sp_bad = await A.run(
                "spawn",
                A.ActionCtx(bot=fake_bot, invoker=staff_user, invoker_id=staff_user.id, channel=fake_ch, text="Exclusive"),
                scope="staff",
            )
            assert r_sp_bad.ok is False

            # ban blocks banning Owners, Tournament Admins, or other Staff, while allowing plain players
            for staff_member in (owner, t_admin, other_staff):
                r_ban_staff = await A.run(
                    "ban",
                    A.ActionCtx(
                        invoker=staff_user, invoker_id=staff_user.id,
                        target=staff_member, target_id=staff_member.id, text="abuse",
                    ),
                    scope="staff",
                )
                assert r_ban_staff.ok is False

            r_ban_player = await A.run(
                "ban",
                A.ActionCtx(
                    invoker=staff_user, invoker_id=staff_user.id,
                    target=plain_player, target_id=plain_player.id, text="cheating",
                ),
                scope="staff",
            )
            assert r_ban_player.ok is True
            assert A.banned(plain_player.id) is not None

        asyncio.run(scenario())
    finally:
        store.close()
        DB.USER_STORE = old_store
        A.reload_state()
