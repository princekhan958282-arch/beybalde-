"""Automated tests for Owner-only Developer access, /developer panel, and Ultimate cap."""

from __future__ import annotations

import asyncio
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


def test_developer_access_is_owner_granted_only(tmp_path, monkeypatch):
    A = _install_temp_admin_state(tmp_path, monkeypatch)
    try:
        owner = SimpleNamespace(id=A.MASTER_ID, roles=[])
        spoofed_role = SimpleNamespace(id=9001, roles=[SimpleNamespace(name="Developer")])
        t_admin = SimpleNamespace(id=9002, roles=[SimpleNamespace(name=A.ADMIN_ROLE)])
        plain_user = SimpleNamespace(id=9003, roles=[])

        assert A.is_developer(owner) is True
        # Discord role name alone NEVER grants Developer access
        assert A.is_developer(spoofed_role) is False
        assert A.is_developer(t_admin) is False
        assert A.is_developer(plain_user) is False
        assert A.is_developer(None) is False

        # Only Owner can run dev_grant / dev_revoke / dev_list
        assert A.may_run(A.REGISTRY["dev_grant"], owner) is True
        assert A.may_run(A.REGISTRY["dev_grant"], t_admin) is False
        assert A.may_run(A.REGISTRY["dev_grant"], spoofed_role) is False

        async def scenario():
            refused = await A.run(
                "dev_grant",
                A.ActionCtx(invoker=t_admin, invoker_id=t_admin.id, target_id=plain_user.id),
            )
            assert refused.ok is False

            granted = await A.run(
                "dev_grant",
                A.ActionCtx(invoker=owner, invoker_id=owner.id, target_id=plain_user.id),
            )
            assert granted.ok is True
            assert A.is_developer(plain_user) is True
            assert A.is_admin(plain_user) is False
            assert A.developer_users() == [plain_user.id]

            listed = await A.run("dev_list", A.ActionCtx(invoker=owner, invoker_id=owner.id))
            assert listed.ok is True
            assert str(plain_user.id) in (listed.embed.description or "")

            revoked = await A.run(
                "dev_revoke",
                A.ActionCtx(invoker=owner, invoker_id=owner.id, target_id=plain_user.id),
            )
            assert revoked.ok is True
            assert A.is_developer(plain_user) is False
            assert A.developer_users() == []

        asyncio.run(scenario())
    finally:
        A.reload_state()


def test_developer_panel_categories_and_command_gate(tmp_path, monkeypatch):
    A = _install_temp_admin_state(tmp_path, monkeypatch)
    from cogs.admin import panel as P

    try:
        dev_user = SimpleNamespace(id=9101, roles=[])
        t_admin = SimpleNamespace(id=9102, roles=[SimpleNamespace(name=A.ADMIN_ROLE)])
        spoofed_role = SimpleNamespace(id=9103, roles=[SimpleNamespace(name="Developer")])
        owner = SimpleNamespace(id=A.MASTER_ID, roles=[])
        A.grant_developer_access(dev_user.id)

        cats = [c[0] for c in A.categories_for(dev_user, scope="developer")]
        assert set(cats) == {"content", "players", "tournament", "codes", "announce"}
        assert "economy" not in cats
        assert "audit" not in cats
        assert "system" not in cats
        assert "ranked" not in cats

        player_keys = {a.key for a in A.actions_in("players", dev_user, scope="developer")}
        assert {"inspect", "find", "setrank", "ban", "unban", "banlist"} <= player_keys
        assert "resetplayer" not in player_keys
        assert "dev_grant" not in player_keys

        async def scenario():
            # Owner-only actions refused when invoked via developer scope
            res = await A.run("resetplayer", A.ActionCtx(invoker=dev_user, target_id=123), scope="developer")
            assert res.ok is False

            res_eco = await A.run("givecoins", A.ActionCtx(invoker=dev_user, target_id=123, amount=100), scope="developer")
            assert res_eco.ok is False

            res_dg = await A.run("dev_grant", A.ActionCtx(invoker=dev_user, target_id=123), scope="developer")
            assert res_dg.ok is False

            dev_panel = P.DeveloperPanel(None, dev_user, None, None)
            assert dev_panel.spec.may_open(dev_user) is True
            assert dev_panel.spec.may_open(t_admin) is False
            assert dev_panel.spec.may_open(spoofed_role) is False
            assert dev_panel.spec.may_open(owner) is True
            assert "up to Ultimate tier" in dev_panel.spec.intro(dev_panel)

            cog = P.AdminCog(MagicMock())
            for denied_user in (t_admin, spoofed_role):
                denied_inter = SimpleNamespace(
                    user=denied_user,
                    guild=None,
                    channel=None,
                    response=SimpleNamespace(send_message=AsyncMock()),
                )
                await cog.developer.callback(cog, denied_inter)
                denied_inter.response.send_message.assert_awaited_once_with("Not authorized.", ephemeral=True)

            ok_inter = SimpleNamespace(
                user=dev_user,
                guild=None,
                channel=None,
                response=SimpleNamespace(send_message=AsyncMock()),
            )
            await cog.developer.callback(cog, ok_inter)
            ok_inter.response.send_message.assert_awaited_once()
            assert isinstance(ok_inter.response.send_message.call_args.kwargs["view"], P.DeveloperPanel)

            # Prefix ;devrole works for Owner and silently ignores non-owners
            silent_ctx = SimpleNamespace(author=t_admin, guild=None, send=AsyncMock())
            await cog.devrole.callback(cog, silent_ctx, "add", "9999")
            silent_ctx.send.assert_not_awaited()

            owner_ctx = SimpleNamespace(author=owner, guild=None, send=AsyncMock())
            await cog.devrole.callback(cog, owner_ctx, "add", "9999")
            owner_ctx.send.assert_awaited_once()
            assert 9999 in A.developer_users()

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
            dev_user = SimpleNamespace(id=9201, roles=[])
            A.grant_developer_access(dev_user.id)
            view = B.CodeBuilderView(None, dev_user.id, max_rarity="Ultimate")
            select = [c for c in view.children if isinstance(c, B.RewardKindSelect)][0]
            values = {o.value for o in select.options}
            assert "bossbey" not in values
            assert {"coins", "blade", "avatar", "bitbeast"} <= values
            assert "Ultimate" in (view.embed().description or "")

            good_inter = SimpleNamespace(user=dev_user, response=SimpleNamespace(send_message=AsyncMock()))
            assert await view.guard(good_inter) is True

            # Modal rejects Exclusive & owner-bound blades for Developer
            modal = B._AddModal(view, "blade", "Add Beyblade", "Beyblade name")
            for forbidden in ("Shadow Dragon King", "Janus Bahamut"):
                modal.field._value = forbidden
                bad_inter = SimpleNamespace(user=dev_user, response=SimpleNamespace(send_message=AsyncMock()))
                await modal.on_submit(bad_inter)
                bad_inter.response.send_message.assert_awaited_once()
                assert view.rewards == []

            # Modal accepts Ultimate blade for Developer and creates code cleanly
            modal.field._value = "Ultimate Valkyrie"
            ok_inter = SimpleNamespace(
                user=dev_user,
                response=SimpleNamespace(is_done=lambda: False, edit_message=AsyncMock(), send_message=AsyncMock()),
            )
            await modal.on_submit(ok_inter)
            assert len(view.rewards) == 1
            assert view.rewards[0]["value"] == "Ultimate Valkyrie"

            redeem_file = str(tmp_path / "redeem_codes.json")
            with patch.object(R, "REDEEM_PATH", redeem_file), patch.object(CS, "REDEEM_PATH", redeem_file):
                create_inter = SimpleNamespace(
                    user=dev_user,
                    response=SimpleNamespace(is_done=lambda: False, edit_message=AsyncMock(), send_message=AsyncMock()),
                )
                await view.create_code_btn.callback(create_inter)
                create_inter.response.edit_message.assert_awaited_once()

        asyncio.run(ui_scenario())
    finally:
        A.reload_state()


def test_developer_actions_enforce_ultimate_cap_and_staff_ban_guard(tmp_path, monkeypatch):
    A = _install_temp_admin_state(tmp_path, monkeypatch)
    from utils import database as DB
    from utils.userstore import UserStore
    from cogs.codes import code_store as CS
    from cogs.codes import redeem as R

    store = UserStore(str(tmp_path / "dev_action_test.db"))
    store.ensure_ready()
    old_store = DB.USER_STORE
    DB.USER_STORE = store
    try:
        dev_user = SimpleNamespace(id=9301, roles=[])
        other_dev = SimpleNamespace(id=9302, roles=[])
        t_admin = SimpleNamespace(id=9303, roles=[SimpleNamespace(name=A.ADMIN_ROLE)])
        plain_player = SimpleNamespace(id=777111, roles=[])
        owner = SimpleNamespace(id=A.MASTER_ID, roles=[])

        A.grant_developer_access(dev_user.id)
        A.grant_developer_access(other_dev.id)
        redeem_file = str(tmp_path / "redeem_codes.json")

        async def scenario():
            with patch.object(R, "REDEEM_PATH", redeem_file), patch.object(CS, "REDEEM_PATH", redeem_file):
                res_ok = await A.run(
                    "code_create",
                    A.ActionCtx(invoker=dev_user, invoker_id=dev_user.id, text="blade:Ultimate Valkyrie uses:5"),
                    scope="developer",
                )
                assert res_ok.ok is True

                for bad_spec in ("blade:Shadow Dragon King uses:5", "blade:Janus Bahamut uses:5"):
                    res_blocked = await A.run(
                        "code_create",
                        A.ActionCtx(invoker=dev_user, invoker_id=dev_user.id, text=bad_spec),
                        scope="developer",
                    )
                    assert res_blocked.ok is False

                res_owner = await A.run(
                    "code_create",
                    A.ActionCtx(invoker=owner, invoker_id=owner.id, text="blade:Shadow Dragon King uses:1"),
                    scope="developer",
                )
                assert res_owner.ok is True

            # givebey / giveavatar capped at Ultimate and non-owner-bound
            r_bey_ok = await A.run(
                "givebey",
                A.ActionCtx(invoker=dev_user, invoker_id=dev_user.id, target_id=plain_player.id, text="Ultimate Valkyrie"),
                scope="developer",
            )
            assert r_bey_ok.ok is True

            for bad_bey in ("Shadow Dragon King", "Janus Bahamut"):
                r_bey_bad = await A.run(
                    "givebey",
                    A.ActionCtx(invoker=dev_user, invoker_id=dev_user.id, target_id=plain_player.id, text=bad_bey),
                    scope="developer",
                )
                assert r_bey_bad.ok is False

            r_av_ok = await A.run(
                "giveavatar",
                A.ActionCtx(invoker=dev_user, invoker_id=dev_user.id, target_id=plain_player.id, text="Shadow Ninja"),
                scope="developer",
            )
            assert r_av_ok.ok is True

            r_av_bad = await A.run(
                "giveavatar",
                A.ActionCtx(invoker=dev_user, invoker_id=dev_user.id, target_id=plain_player.id, text="Omega Prime"),
                scope="developer",
            )
            assert r_av_bad.ok is False

            # spawn allows normal, blocks Exclusive
            fake_spawn_cog = SimpleNamespace(_do_spawn=AsyncMock())
            fake_bot = SimpleNamespace(get_cog=lambda name: fake_spawn_cog if name == "SpawnCog" else None)
            fake_ch = SimpleNamespace(mention="#spawn")

            r_sp_ok = await A.run(
                "spawn",
                A.ActionCtx(bot=fake_bot, invoker=dev_user, invoker_id=dev_user.id, channel=fake_ch),
                scope="developer",
            )
            assert r_sp_ok.ok is True
            fake_spawn_cog._do_spawn.assert_awaited_once_with(fake_ch, exclusive_only=False)

            r_sp_bad = await A.run(
                "spawn",
                A.ActionCtx(bot=fake_bot, invoker=dev_user, invoker_id=dev_user.id, channel=fake_ch, text="Exclusive"),
                scope="developer",
            )
            assert r_sp_bad.ok is False

            # ban blocks banning Owners, Tournament Admins, or other Developers, while allowing plain players
            for staff_member in (owner, t_admin, other_dev):
                r_ban_staff = await A.run(
                    "ban",
                    A.ActionCtx(
                        invoker=dev_user, invoker_id=dev_user.id,
                        target=staff_member, target_id=staff_member.id, text="abuse",
                    ),
                    scope="developer",
                )
                assert r_ban_staff.ok is False

            r_ban_player = await A.run(
                "ban",
                A.ActionCtx(
                    invoker=dev_user, invoker_id=dev_user.id,
                    target=plain_player, target_id=plain_player.id, text="cheating",
                ),
                scope="developer",
            )
            assert r_ban_player.ok is True
            assert A.banned(plain_player.id) is not None

        asyncio.run(scenario())
    finally:
        store.close()
        DB.USER_STORE = old_store
        A.reload_state()
