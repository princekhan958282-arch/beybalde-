"""Regression tests for safe account transfers (`;backup` / `;restore`) and stale avatar handling."""
from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from cogs.casino import casino_wallet
from cogs.codes import backup as BC
from cogs.codes import code_store as CS
from utils import bey_components as BD_COMP
from utils import database as DB
from utils.userstore import UserStore


def _member(uid: int, name: str | None = None) -> SimpleNamespace:
    nm = name or f"User{uid}"
    return SimpleNamespace(
        id=uid,
        name=nm,
        display_name=nm,
        mention=f"<@{uid}>",
        bot=False,
        display_avatar=SimpleNamespace(url="https://example.com/av.png"),
        send=AsyncMock(),
    )


def _ctx(author: SimpleNamespace) -> SimpleNamespace:
    msg = SimpleNamespace(delete=AsyncMock())
    return SimpleNamespace(author=author, message=msg, send=AsyncMock())


class BackupRestoreTransferTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        root = Path(self.temp.name)
        self.db_path = str(root / "users.db")
        self.avatars_path = str(root / "avatar_inventory.json")
        self.backup_path = str(root / "backup_codes.json")
        self.wallet_path = root / "casino_wallets.json"

        self.store = UserStore(self.db_path, str(root / "users.json"))
        self.store.ensure_ready()

        # Patch all persistence paths & bot tasks cleanly
        self.patches = [
            patch.object(DB, "USER_STORE", self.store),
            patch.object(DB, "USERS_DB_PATH", self.db_path),
            patch.object(DB, "AVATARS_PATH", self.avatars_path),
            patch.object(CS, "BACKUP_PATH", self.backup_path),
            patch.object(BC, "BACKUP_PATH", self.backup_path),
            patch.object(casino_wallet, "WALLET_FILE", self.wallet_path),
        ]
        for pt in self.patches:
            pt.start()

        with patch("cogs.codes.backup.tasks.Loop.start", return_value=None):
            self.cog = BC.BackupCog(SimpleNamespace(wait_until_ready=AsyncMock()))

    async def asyncTearDown(self):
        for pt in reversed(self.patches):
            pt.stop()
        try:
            self.store.close()
        except Exception:
            pass
        try:
            self.temp.cleanup()
        except Exception:
            pass

    async def _seed_rich_source(self, uid: int = 101) -> dict:
        prof = DB._default_profile(str(uid))
        prof["inventory"] = ["Dranzer", "Draciel F"]
        prof["active_beyblade"] = "Dranzer"
        prof["coins"] = 50_000
        prof["xp"] = 12_500
        prof["wins"] = 25
        prof["losses"] = 4
        prof["avatar_inventory"] = ["avatar_og_tyson"]
        prof["equipped_avatar"] = "avatar_og_tyson"
        prof["avatar_copies"] = {"avatar_og_tyson": 2}
        prof["avatar"] = {"cards": {"avatar_og_tyson": {"stars": 3, "level": 5}}}
        prof["avatar_rewards"] = {"r1": {"avatar_id": "avatar_og_tyson", "state": "keep"}}
        prof["avatar_revision"] = 5
        BD_COMP.reconcile(prof)
        self.store.put_one(str(uid), prof)
        await casino_wallet.set_balance(uid, 12_000)
        async with casino_wallet._lock:
            w = casino_wallet._load()
            w[str(uid)]["premium"] = {"tier": "gold", "expires_at": 9999999999}
            casino_wallet._save(w)
        return prof

    async def _generate_code(self, uid: int) -> str:
        author = _member(uid, "OldAccount")
        ctx = _ctx(author)
        await self.cog.backup.callback(self.cog, ctx)
        data = json.loads(Path(self.backup_path).read_text(encoding="utf-8"))
        return data["by_user"][str(uid)]

    async def test_transfer_with_mismatched_avatar_revision_succeeds_and_preserves_avatars(self):
        await self._seed_rich_source(101)
        code = await self._generate_code(101)

        # Target already has higher avatar_revision (e.g. 12) and some existing progress
        target_prof = DB._default_profile("202")
        target_prof["coins"] = 500
        target_prof["avatar_inventory"] = ["avatar_x003"]
        target_prof["avatar_revision"] = 12
        BD_COMP.reconcile(target_prof)
        self.store.put_one("202", target_prof)

        target_ctx = _ctx(_member(202, "NewAccount"))
        confirm_view = MagicMock(value=True, wait=AsyncMock())
        with patch("cogs.codes.backup.ConfirmRestore", return_value=confirm_view):
            await self.cog.restore.callback(self.cog, target_ctx, code)

        # Verify target received FULL progress & avatars cleanly without stale-avatar error
        restored = await DB.get_user(202)
        self.assertEqual(restored["user_id"], "202")
        self.assertEqual(restored["coins"], 50_000)
        self.assertEqual(restored["inventory"], ["Dranzer", "Draciel F"])
        self.assertEqual(restored["avatar_inventory"], ["avatar_og_tyson"])
        self.assertEqual(restored["equipped_avatar"], "avatar_og_tyson")
        self.assertEqual(restored["avatar_copies"], {"avatar_og_tyson": 2})
        self.assertGreater(restored["avatar_revision"], 12)
        self.assertEqual(await casino_wallet.get_balance(202), 12_000)

        # Verify source was cleanly wiped AFTER transfer completed and code was marked used
        wiped = await DB.get_user(101)
        self.assertEqual(wiped["coins"], 0)
        self.assertEqual(wiped["inventory"], [])
        self.assertEqual(wiped["avatar_inventory"], [])
        self.assertIsNone(wiped["equipped_avatar"])
        self.assertEqual(await casino_wallet.get_balance(101), 0)

        store_data = json.loads(Path(self.backup_path).read_text(encoding="utf-8"))
        self.assertEqual(store_data["codes"][code]["used_by"], 202)

    async def test_apply_stale_avatar_error_does_not_erase_old_account_or_burn_code(self):
        await self._seed_rich_source(101)
        code = await self._generate_code(101)
        before_source = copy.deepcopy(await DB.get_user(101))
        before_target = copy.deepcopy(await DB.get_user(202))

        target_ctx = _ctx(_member(202, "NewAccount"))
        with (
            patch("cogs.codes.backup._apply", new=AsyncMock(side_effect=ValueError("Stale avatar profile; reload before saving."))),
            patch("cogs.codes.backup._wipe", new=AsyncMock()) as mock_wipe,
        ):
            await self.cog.restore.callback(self.cog, target_ctx, code)

        # Critical invariant: _wipe was NEVER called and old account + casino + code stay 100% intact
        mock_wipe.assert_not_awaited()
        self.assertEqual(await DB.get_user(101), before_source)
        self.assertEqual(await casino_wallet.get_balance(101), 12_000)
        self.assertEqual(await DB.get_user(202), before_target)
        store_data = json.loads(Path(self.backup_path).read_text(encoding="utf-8"))
        self.assertIsNone(store_data["codes"][code]["used_by"])
        self.assertEqual(store_data["by_user"]["101"], code)

    async def test_wallet_error_inside_apply_rolls_back_target_without_wiping_source(self):
        await self._seed_rich_source(101)
        code = await self._generate_code(101)
        before_source = copy.deepcopy(await DB.get_user(101))
        before_target = copy.deepcopy(await DB.get_user(202))
        await casino_wallet.set_balance(202, 250)

        target_ctx = _ctx(_member(202, "NewAccount"))
        with patch.object(casino_wallet, "_save", side_effect=OSError("disk full")):
            await self.cog.restore.callback(self.cog, target_ctx, code)

        # Target DB rolled back; source untouched; wallet untouched; code unused
        self.assertEqual(await DB.get_user(101), before_source)
        self.assertEqual(await casino_wallet.get_balance(101), 12_000)
        after_target = await DB.get_user(202)
        self.assertEqual(after_target["coins"], before_target["coins"])
        self.assertEqual(after_target["inventory"], before_target["inventory"])
        self.assertEqual(await casino_wallet.get_balance(202), 250)
        store_data = json.loads(Path(self.backup_path).read_text(encoding="utf-8"))
        self.assertIsNone(store_data["codes"][code]["used_by"])

    async def test_wipe_failure_rolls_back_target_and_keeps_code_valid(self):
        await self._seed_rich_source(101)
        code = await self._generate_code(101)
        before_source = copy.deepcopy(await DB.get_user(101))
        before_target = copy.deepcopy(await DB.get_user(202))

        target_ctx = _ctx(_member(202, "NewAccount"))
        with patch("cogs.codes.backup._wipe", new=AsyncMock(side_effect=RuntimeError("db down"))):
            await self.cog.restore.callback(self.cog, target_ctx, code)

        # Neither duplication nor data loss: target reverted, source intact, code unused
        self.assertEqual(await DB.get_user(101), before_source)
        after_target = await DB.get_user(202)
        self.assertEqual(after_target["coins"], before_target["coins"])
        self.assertEqual(after_target["inventory"], before_target["inventory"])
        self.assertEqual(await casino_wallet.get_balance(202), 0)
        store_data = json.loads(Path(self.backup_path).read_text(encoding="utf-8"))
        self.assertIsNone(store_data["codes"][code]["used_by"])

    async def test_code_save_failure_rolls_back_both_accounts(self):
        await self._seed_rich_source(101)
        code = await self._generate_code(101)
        before_source = copy.deepcopy(await DB.get_user(101))
        before_target = copy.deepcopy(await DB.get_user(202))

        target_ctx = _ctx(_member(202, "NewAccount"))
        with patch("cogs.codes.backup.save", side_effect=OSError("io error")):
            await self.cog.restore.callback(self.cog, target_ctx, code)

        after_source = await DB.get_user(101)
        after_target = await DB.get_user(202)
        self.assertEqual(after_source["coins"], before_source["coins"])
        self.assertEqual(after_source["inventory"], before_source["inventory"])
        self.assertEqual(after_source["avatar_inventory"], before_source["avatar_inventory"])
        self.assertEqual(await casino_wallet.get_balance(101), 12_000)
        self.assertEqual(after_target["coins"], before_target["coins"])
        self.assertEqual(after_target["inventory"], before_target["inventory"])
        self.assertEqual(await casino_wallet.get_balance(202), 0)


if __name__ == "__main__":
    unittest.main()
