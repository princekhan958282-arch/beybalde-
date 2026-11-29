"""Comprehensive tests for the 3-Beyblade Burst Rival & Deck system."""
from __future__ import annotations

import asyncio
import copy
import random
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from cogs.battle.battle import BattleCog
from cogs.battle.boss import boss_copy as BC_BOSS, boss_info as BI_BOSS
from cogs.battle.session import BattleSession
from cogs.battle.ui import BlindDeckPickView
from cogs.economy.shop import MarketplaceCog, apply_part_purchase
from cogs.extras.trade import TradeView
from cogs.ui.deck_ui import DeckCog, DeckView
from cogs.ui.inventory_ui import InventoryView
from utils import bey_components as BC
from utils import bey_deck as BD
from utils import database as DB
from utils import inventory as INV
from utils import snapshot as SN
from utils.bey_components import equip, reconcile, select_instance
from utils.custom_bey import allowed_triggers, build as build_custom_bey
from utils.loadout import part_bonuses
from utils.userstore import UserStore


def _make_custom(name: str = "Test Custom"):
    doc = build_custom_bey(
        name, "Attack", 100, 100, 100, 95, ["heal"],
        "Custom Strike", 120, "none",
        "https://example.com/bey.png",
        [allowed_triggers("heal")[0]],
    )
    doc["approval_status"] = "approved"
    return doc


def _member(uid: int, name: str | None = None) -> SimpleNamespace:
    nm = name or f"User{uid}"
    return SimpleNamespace(
        id=uid,
        name=nm,
        display_name=nm,
        mention=f"<@{uid}>",
        bot=False,
        display_avatar=SimpleNamespace(url="https://example.com/av.png"),
    )


def _dummy_interaction(user: SimpleNamespace, *, values: list[str] | None = None) -> SimpleNamespace:
    resp = SimpleNamespace(
        send_message=AsyncMock(),
        edit_message=AsyncMock(),
        defer=AsyncMock(),
        is_done=lambda: False,
    )
    followup = SimpleNamespace(send=AsyncMock())
    data = {"values": values} if values is not None else {}
    return SimpleNamespace(user=user, response=resp, followup=followup, data=data)


class DeckPersistenceAndSyncTests(unittest.TestCase):
    def test_legacy_migration_bootstraps_slot1_and_enforces_unique_species(self):
        p = {
            "inventory": ["Dranzer", "Dranzer", "Draciel F", "Dead Phoenix"],
            "active_beyblade": "Dranzer",
            "parts": [],
            "equipped_parts": [],
            "coins": 1000,
        }
        reconcile(p)
        slots = BD.get_deck_slots(p)
        self.assertEqual(slots[0]["name"], "Dranzer")
        self.assertIsNone(slots[1])
        self.assertIsNone(slots[2])

        # Second Dranzer copy has different instance_id, still rejected as duplicate species
        dranzer_dup_id = p["bey_instances"][1]["instance_id"]
        with self.assertRaises(BD.DeckError):
            BD.set_deck_slot(p, 1, instance_id=dranzer_dup_id)

        BD.set_deck_slot(p, 1, bey_name="Draciel F")
        BD.set_deck_slot(p, 2, bey_name="Dead Phoenix")
        slots = BD.get_deck_slots(p)
        self.assertEqual([s["name"] for s in slots], ["Dranzer", "Draciel F", "Dead Phoenix"])

        # Swap Slot 1 & Slot 2 syncs active_beyblade & active_bey_instance
        BD.swap_deck_slots(p, 0, 1)
        self.assertEqual(p["active_beyblade"], "Draciel F")
        self.assertEqual([s["name"] for s in BD.get_deck_slots(p)], ["Draciel F", "Dranzer", "Dead Phoenix"])

        # Clearing Slot 1 is blocked while Slot 2/3 hold Beys, clearing Slot 2/3 works
        with self.assertRaises(BD.DeckError):
            BD.clear_deck_slot(p, 0)
        removed = BD.clear_deck_slot(p, 2)
        self.assertEqual(removed["name"], "Dead Phoenix")
        self.assertEqual([s["name"] if s else None for s in BD.get_deck_slots(p)], ["Draciel F", "Dranzer", None])

    def test_legacy_select_instance_swaps_with_existing_deck_slot(self):
        p = {"inventory": ["Dranzer", "Draciel F"], "active_beyblade": "Dranzer", "parts": [], "equipped_parts": []}
        reconcile(p)
        BD.set_deck_slot(p, 1, bey_name="Draciel F")
        draciel_iid = p["bey_instances"][1]["instance_id"]

        select_instance(p, draciel_iid)
        slots = BD.get_deck_slots(p)
        self.assertEqual(slots[0]["name"], "Draciel F")
        self.assertEqual(slots[1]["name"], "Dranzer")
        self.assertEqual(p["active_beyblade"], "Draciel F")

    def test_custom_bey_and_boss_copy_slots_and_storage_exemption(self):
        p = {
            "inventory": ["Dranzer", "Draciel F", "Dead Phoenix"],
            "active_beyblade": "Dranzer",
            "parts": [],
            "equipped_parts": [],
            "inventory_capacity": 2,
            "bey_progress": {},
        }
        reconcile(p)
        BD.set_deck_slot(p, 1, bey_name="Draciel F")
        BD.set_deck_slot(p, 2, bey_name="Dead Phoenix")
        # All 3 distinct deck copies live inside the deck -> 0 stored overflow
        self.assertEqual(INV.stored_used(p), 0)

        # Replace Slot 2 with approved custom bey and Slot 3 with rolled Boss Copy
        p["custom_bey"] = _make_custom("Nova Custom")
        copy_doc = BC_BOSS.roll_copy(BI_BOSS.REGISTRY["drakos"], rng=random.Random(7))
        BC_BOSS.grant_copy(p, copy_doc)
        BD.set_deck_slot(p, 1, custom=True)
        BD.set_deck_slot(p, 2, copy_id=copy_doc["id"])

        slots = BD.get_deck_slots(p)
        self.assertEqual(slots[0]["kind"], "instance")
        self.assertEqual(slots[1]["kind"], "custom")
        self.assertEqual(slots[2]["kind"], "copy")

        sc2, b2, c2 = BD.scoped_profile_for_slot(p, slots[1])
        self.assertTrue(sc2["active_custom_bey"])
        self.assertEqual(b2["name"], "Nova Custom")
        self.assertIsNone(c2)
        self.assertEqual(sc2["equipped_parts"], [])

        sc3, b3, c3 = BD.scoped_profile_for_slot(p, slots[2])
        self.assertEqual(sc3["active_copy"], copy_doc["id"])
        self.assertFalse(sc3.get("active_custom_bey"))
        self.assertEqual(c3["id"], copy_doc["id"])
        self.assertEqual(b3["name"], copy_doc["name"])
        self.assertEqual(sc3["equipped_parts"], [])


class DeckAsyncIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = str(Path(self.temp.name) / "users.db")
        self.store = UserStore(self.db_path, str(Path(self.temp.name) / "users.json"))
        self.store.ensure_ready()
        self.patches = [
            patch.object(DB, "USER_STORE", self.store),
            patch.object(DB, "USERS_DB_PATH", self.db_path),
            patch.object(DB, "AVATARS_PATH", str(Path(self.temp.name) / "avatar_inventory.json")),
        ]
        for pt in self.patches:
            pt.start()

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

    def _seed_player(
        self,
        uid: int,
        beys: list[str],
        *,
        coins: int = 10_000,
        custom: dict | None = None,
        boss_copies: list[dict] | None = None,
    ) -> dict:
        prof = DB._default_profile(str(uid))
        prof["inventory"] = list(beys)
        prof["active_beyblade"] = beys[0] if beys else None
        prof["coins"] = coins
        prof["inventory_capacity"] = 25
        if custom is not None:
            prof["custom_bey"] = custom
        if boss_copies:
            for c in boss_copies:
                BC_BOSS.grant_copy(prof, c)
        reconcile(prof)
        self.store.put_one(str(uid), prof)
        return prof

    async def test_per_slot_part_isolation_and_payout_preserves_slot1(self):
        self._seed_player(1, ["Dranzer", "Draciel F", "Dead Phoenix"])
        self._seed_player(2, ["Brave Valkyrie", "Vanish Fafnir", "Bloody Longinus"])

        def setup_p1(p):
            apply_part_purchase(p, "Nexus Disk")
            apply_part_purchase(p, "Destroy Driver")
            reconcile(p)
            equip(p, "Destroy Driver")  # on Slot 1 Dranzer
            draciel_id = p["bey_instances"][1]["instance_id"]
            select_instance(p, draciel_id)
            equip(p, "Nexus Disk")    # on Draciel F
            select_instance(p, p["bey_instances"][0]["instance_id"])
            BD.set_deck_slot(p, 1, instance_id=draciel_id)
            p.setdefault("bey_progress", {})["Draciel F"] = {"xp": 4500}

        await DB.mutate_user(1, setup_p1)
        p1_prof = await DB.get_user(1)
        slot1_id = p1_prof["active_bey_instance"]
        slot2_entry = BD.get_deck_slots(p1_prof)[1]
        scoped2, blade2, _ = BD.scoped_profile_for_slot(p1_prof, slot2_entry)
        expected_slot2_deltas = part_bonuses(scoped2, blade2)

        m1, m2 = _member(1, "A"), _member(2, "B")
        ch = MagicMock()
        ch.guild = None
        ch.send = AsyncMock(return_value=MagicMock(edit=AsyncMock()))
        bot = SimpleNamespace(dispatch=lambda *a, **k: None)
        b2 = await BattleCOG_resolve(await DB.get_user(2), BD.get_deck_slots(await DB.get_user(2))[0])

        session = await BattleSession.create(
            bot=bot,
            channel=ch,
            p1=m1,
            p2=m2,
            blade1=copy.deepcopy(blade2),
            blade2=copy.deepcopy(b2),
            ranked=False,
            payout=True,
            avatars_enabled=False,
            profiles={str(m1.id): scoped2},
        )
        self.assertEqual(session.part_deltas[str(m1.id)], expected_slot2_deltas)
        self.assertEqual(session.blades[str(m1.id)]["name"], "Draciel F")

        # Complete session with payout=True: Slot 1 in DB must NEVER be overwritten by Slot 2
        session.hp[str(m2.id)] = 0
        await session._end_battle()

        after_p1 = await DB.get_user(1)
        self.assertEqual(after_p1["active_beyblade"], "Dranzer")
        self.assertEqual(after_p1["active_bey_instance"], slot1_id)
        self.assertEqual(BD.get_deck_slots(after_p1)[0]["name"], "Dranzer")
        self.assertEqual(BD.get_deck_slots(after_p1)[1]["name"], "Draciel F")
        self.assertGreater(after_p1["bey_progress"]["Draciel F"]["xp"], 4500)

    async def test_boss_copy_and_custom_bey_battle_slot_resolution(self):
        copy_doc = BC_BOSS.roll_copy(BI_BOSS.REGISTRY["drakos"], rng=random.Random(11))
        self._seed_player(1, ["Dranzer"], custom=_make_custom("Custom Alpha"), boss_copies=[copy_doc])
        self._seed_player(2, ["Draciel F"])

        def equip_slots(p):
            BD.set_deck_slot(p, 1, custom=True)
            BD.set_deck_slot(p, 2, copy_id=copy_doc["id"])

        await DB.mutate_user(1, equip_slots)
        p1 = await DB.get_user(1)
        slots = BD.get_deck_slots(p1)
        b_custom, sp_custom, custom_copy = BattleCog._resolve_slot_fighter(p1, slots[1], bey_level=50)
        b_copy, sp_copy, resolved_copy = BattleCog._resolve_slot_fighter(p1, slots[2], bey_level=None)
        with self.assertRaises(ValueError):
            BattleCog._resolve_slot_fighter(p1, slots[2], bey_level=50)

        self.assertTrue(sp_custom["active_custom_bey"])
        self.assertIsNone(custom_copy)
        self.assertEqual(b_custom["name"], "Custom Alpha")
        self.assertEqual(sp_copy["active_copy"], copy_doc["id"])
        self.assertEqual(resolved_copy["id"], copy_doc["id"])
        self.assertEqual(b_copy["name"], copy_doc["name"])

        m1, m2 = _member(1), _member(2)
        p2 = await DB.get_user(2)
        b2, _, _ = BattleCog._resolve_slot_fighter(p2, BD.get_deck_slots(p2)[0], bey_level=None)
        ch = MagicMock(guild=None, send=AsyncMock())
        session_copy = await BattleSession.create(
            bot=SimpleNamespace(dispatch=lambda *a, **k: None),
            channel=ch,
            p1=m1,
            p2=m2,
            blade1=copy.deepcopy(b_copy),
            blade2=copy.deepcopy(b2),
            ranked=False,
            payout=False,
            bey_level=None,
            avatars_enabled=False,
            profiles={str(m1.id): sp_copy},
        )
        self.assertEqual(session_copy.part_deltas[str(m1.id)], {})

    async def test_economy_guards_quicksell_market_trade_and_snapshot(self):
        self._seed_player(1, ["Dranzer", "Draciel F", "Dead Phoenix", "Draciel F"])
        self._seed_player(2, ["Brave Valkyrie", "Vanish Fafnir"])
        await DB.mutate_user(1, lambda p: (BD.set_deck_slot(p, 1, bey_name="Draciel F"), BD.set_deck_slot(p, 2, bey_name="Dead Phoenix")))
        await DB.mutate_user(2, lambda p: BD.set_deck_slot(p, 1, bey_name="Vanish Fafnir"))

        # Snapshot preserves equipped_deck across section restore
        snap = SN.collect()
        await self.store.put_one_async("1", DB._default_profile("1")) if hasattr(self.store, "put_one_async") else self.store.put_one("1", DB._default_profile("1"))
        await SN.restore(snap, ["beys"])
        restored = await DB.get_user(1)
        self.assertEqual([s["name"] for s in BD.get_deck_slots(restored)], ["Dranzer", "Draciel F", "Dead Phoenix"])

        # Marketplace blocks single-copy Slot 3 Dead Phoenix
        ctx1 = SimpleNamespace(author=_member(1), send=AsyncMock())
        shop_cog = MarketplaceCog(SimpleNamespace())
        await MarketplaceCog.sellbey.callback(shop_cog, ctx1, args="Dead Phoenix 1000")
        self.assertIn("Deck Slot 3", ctx1.send.call_args.args[0])

        # Marketplace allows selling spare Draciel F (2 owned) while preserving Slot 2 Draciel F
        await MarketplaceCog.sellbey.callback(shop_cog, ctx1, args="Draciel F 1000")
        after_list = await DB.get_user(1)
        self.assertEqual(len(after_list["marketplace_listings"]), 1)
        self.assertEqual(BD.get_deck_slots(after_list)[1]["name"], "Draciel F")

        # Trade blocks trading single-copy Slot 2 Vanish Fafnir from User 2
        trade = TradeView(SimpleNamespace(release=lambda *a: None), _member(1), _member(2))
        trade.offers = {1: "Dead Phoenix", 2: "Vanish Fafnir"}
        msg = SimpleNamespace(edit=AsyncMock(), guild=None)
        trade.message = msg
        with patch("cogs.extras.trade._log_trade"):
            await trade.complete_trade()
        self.assertFalse(trade.finished)
        after_u1, after_u2 = await DB.get_user(1), await DB.get_user(2)
        self.assertIn("Dead Phoenix", after_u1["inventory"])
        self.assertIn("Vanish Fafnir", after_u2["inventory"])

    async def test_boss_copy_remove_clears_slot3(self):
        copy_doc = BC_BOSS.roll_copy(BI_BOSS.REGISTRY["drakos"], rng=random.Random(19))
        self._seed_player(1, ["Dranzer", "Draciel F"], boss_copies=[copy_doc])
        await DB.mutate_user(1, lambda p: (BD.set_deck_slot(p, 1, bey_name="Draciel F"), BD.set_deck_slot(p, 2, copy_id=copy_doc["id"])))

        gone = await BC_BOSS.remove_copy(1, copy_doc["id"])
        self.assertIsNotNone(gone)
        p1 = await DB.get_user(1)
        self.assertEqual([s["name"] if s else None for s in BD.get_deck_slots(p1)], ["Dranzer", "Draciel F", None])

    async def test_blind_deck_pick_and_rival_3v3_flow(self):
        p1 = self._seed_player(1, ["Dranzer", "Draciel F", "Dead Phoenix"])
        p2 = self._seed_player(2, ["Brave Valkyrie", "Vanish Fafnir", "Bloody Longinus"])
        await DB.mutate_user(1, lambda p: (BD.set_deck_slot(p, 1, bey_name="Draciel F"), BD.set_deck_slot(p, 2, bey_name="Dead Phoenix")))
        await DB.mutate_user(2, lambda p: (BD.set_deck_slot(p, 1, bey_name="Vanish Fafnir"), BD.set_deck_slot(p, 2, bey_name="Bloody Longinus")))

        p1 = await DB.get_user(1)
        p2 = await DB.get_user(2)
        m1, m2 = _member(1, "Tyson"), _member(2, "Kai")

        pick_view = BlindDeckPickView([
            (m1, BD.filled_deck_slots(p1)),
            (m2, BD.filled_deck_slots(p2)),
        ])
        # Single player lock-in -> still waiting for opponent (False), all locked -> True
        self.assertFalse(pick_view.select_slot(m1.id, 2))
        self.assertTrue(pick_view.select_slot(m2.id, 1))
        self.assertEqual(pick_view.picks[m1.id], 2)
        self.assertEqual(pick_view.picks[m2.id], 1)

        # Timeout fallback sets unpicked player to Slot 0 (Primary)
        timeout_view = BlindDeckPickView([
            (m1, BD.filled_deck_slots(p1)),
            (m2, BD.filled_deck_slots(p2)),
        ])
        timeout_view.select_slot(m1.id, 1)
        await timeout_view.on_timeout()
        self.assertEqual(timeout_view.picks[m1.id], 1)
        self.assertEqual(timeout_view.picks[m2.id], 0)

        # Gate rejects <3 deck slots for rivalbattle while keeping ;battle registered
        self._seed_player(3, ["Dranzer", "Draciel F"])
        await DB.mutate_user(3, lambda p: BD.set_deck_slot(p, 1, bey_name="Draciel F"))
        cog = BattleCog(SimpleNamespace(dispatch=lambda *a, **k: None))
        ctx_short = SimpleNamespace(author=_member(3, "Max"), channel=MagicMock(guild=None), send=AsyncMock())
        await cog.rivalbattle.callback(cog, ctx_short, m2)
        self.assertIn("all 3 Deck Slots", ctx_short.send.call_args.args[0])
        self.assertEqual(cog.battle.name, "battle")

        # 1v1 ;battle with single-slot users skips BlindDeckPickView; multi-slot uses BlindDeckPickView
        self._seed_player(4, ["Dranzer"])
        self._seed_player(5, ["Draciel F"])
        for label_pair, expect_picker in (((_member(4), _member(5)), False), ((m1, _member(5)), True)):
            a_m, b_m = label_pair
            sent_views = []
            async def fake_send(*args, **kwargs):
                if "view" in kwargs and kwargs["view"] is not None:
                    sent_views.append(kwargs["view"])
                return MagicMock(edit=AsyncMock())

            ctx_1v1 = SimpleNamespace(author=a_m, channel=MagicMock(guild=None, send=AsyncMock()), send=AsyncMock(side_effect=fake_send))
            fake_chall = MagicMock()
            fake_chall.accepted = True
            fake_chall.wait = AsyncMock()
            fake_pick = MagicMock()
            fake_pick.picks = {a_m.id: 0, b_m.id: 0}
            fake_pick.wait = AsyncMock()
            fake_sess = MagicMock()
            fake_sess.run = AsyncMock()
            with (
                patch("cogs.battle.battle.ChallengeView", return_value=fake_chall),
                patch("cogs.battle.battle.BlindDeckPickView", return_value=fake_pick) as mock_pick_cls,
                patch.object(BattleSession, "create", new=AsyncMock(return_value=fake_sess)),
                patch("cogs.battle.battle._resolve_dual_special", new=AsyncMock()),
            ):
                await cog.battle.callback(cog, ctx_1v1, b_m)
                self.assertEqual(mock_pick_cls.called, expect_picker)

        # _run_rival_match cycles strictly Slot 1 -> Slot 2 -> Slot 3 -> Slot 1 up to 3 points
        def _team(prof: dict):
            out = []
            for s_idx, entry in BD.filled_deck_slots(prof):
                bl, sc, _cp = BattleCog._resolve_slot_fighter(prof, entry, None)
                out.append((s_idx, entry, bl, sc))
            return out

        team1 = _team(p1)
        team2 = _team(p2)
        created_sessions: list[tuple[str, str, bool]] = []
        outcomes = [
            (m1.id, {str(m2.id): "spin"}),       # R1 Slot 1: Tyson +1 (1-0)
            (m2.id, {str(m1.id): "spin"}),       # R2 Slot 2: Kai   +1 (1-1)
            (m1.id, {str(m2.id): "spin"}),       # R3 Slot 3: Tyson +1 (2-1)
            (m1.id, {str(m2.id): "burst"}),      # R4 Slot 1: Tyson +2 (4-1 >= 3 win!)
        ]

        async def fake_create(**kwargs):
            w_id, finishes = outcomes[len(created_sessions)]
            created_sessions.append((kwargs["blade1"]["name"], kwargs["blade2"]["name"], kwargs["payout"]))
            sess = MagicMock()
            sess.winner_id = w_id
            sess.finish_for = lambda lid: finishes[lid]
            sess.run = AsyncMock()
            return sess

        ctx_match = SimpleNamespace(
            author=m1,
            channel=MagicMock(guild=None),
            send=AsyncMock(),
        )
        with (
            patch.object(BattleSession, "create", side_effect=fake_create),
            patch("cogs.battle.battle._resolve_dual_special", new=AsyncMock()),
        ):
            await cog._run_rival_match(ctx_match, m2, team1, team2, ranked=False)

        self.assertEqual(created_sessions, [
            ("Dranzer", "Brave Valkyrie", False),
            ("Draciel F", "Vanish Fafnir", False),
            ("Dead Phoenix", "Bloody Longinus", False),
            ("Dranzer", "Brave Valkyrie", False),
        ])
        after1, after2 = await DB.get_user(1), await DB.get_user(2)
        self.assertEqual(after1["wins"], 1)
        self.assertEqual(after2["losses"], 1)
        # Every fought slot receives Bey XP
        for bname in ("Dranzer", "Draciel F", "Dead Phoenix"):
            self.assertGreater((after1.get("bey_progress") or {}).get(bname, {}).get("xp", 0), 0)

    async def test_deck_cog_and_inventory_view_controls(self):
        self._seed_player(1, ["Dranzer", "Draciel F", "Dead Phoenix"])
        m1 = _member(1, "Tyson")
        cog = DeckCog(SimpleNamespace())
        ctx = SimpleNamespace(author=m1, send=AsyncMock())

        await cog.deck_set.callback(cog, ctx, 2, bey="Draciel F")
        await cog.deck_set.callback(cog, ctx, 3, bey="Dead Phoenix")
        p1 = await DB.get_user(1)
        self.assertEqual([s["name"] for s in BD.get_deck_slots(p1)], ["Dranzer", "Draciel F", "Dead Phoenix"])

        await cog.deck_swap.callback(cog, ctx, 1, 2)
        p1 = await DB.get_user(1)
        self.assertEqual(p1["active_beyblade"], "Draciel F")
        self.assertEqual([s["name"] for s in BD.get_deck_slots(p1)], ["Draciel F", "Dranzer", "Dead Phoenix"])

        await cog.deck_clear.callback(cog, ctx, 3)
        p1 = await DB.get_user(1)
        self.assertEqual([s["name"] if s else None for s in BD.get_deck_slots(p1)], ["Draciel F", "Dranzer", None])

        # DeckView renders cleanly without coroutine warnings
        dv = await DeckView.create(m1, m1)
        emb = dv.build_embed()
        self.assertIn("2/3 Slots Equipped", emb.description)

        # InventoryView shows deck badges and Slot 2 / Slot 3 buttons on Bey detail
        inv = await InventoryView.create(m1, m1)
        dragoon_item = next(it for it in inv._cache["bey"] if it["name"] == "Dead Phoenix")
        inv.detail = dragoon_item
        inv._rebuild()
        labels = [getattr(c, "label", "") for c in inv.children]
        self.assertTrue(any("Slot 2" in lbl for lbl in labels))
        self.assertTrue(any("Slot 3" in lbl for lbl in labels))

        # Equip Dead Phoenix into Slot 3 via InventoryView callback
        slot3_cb = inv._make_deck_slot_cb(2)
        await slot3_cb(_dummy_interaction(m1))
        p1_after = await DB.get_user(1)
        self.assertEqual(BD.get_deck_slots(p1_after)[2]["name"], "Dead Phoenix")

    async def test_1v1_battle_picks_any_owned_bey_without_deck_and_ends_after_match(self):
        copy_doc = BC_BOSS.roll_copy(BI_BOSS.REGISTRY["drakos"], rng=random.Random(23))
        # Seed Player 1 with multiple owned Beys, stock duplicate Dranzer, Custom Bey, Boss Copy
        # WITHOUT filling Deck Slots 2 or 3.
        self._seed_player(
            10,
            ["Dranzer", "Dranzer", "Draciel F", "Dead Phoenix"],
            custom=_make_custom("Custom Spark"),
            boss_copies=[copy_doc],
        )
        # Equip Destroy Driver on the second Dranzer copy so it differs from Slot 1 Dranzer
        def mod_second_dranzer(p):
            apply_part_purchase(p, "Destroy Driver")
            reconcile(p)
            second_id = p["bey_instances"][1]["instance_id"]
            select_instance(p, second_id)
            equip(p, "Destroy Driver")
            # Re-equip first Dranzer back to Slot 1
            select_instance(p, p["bey_instances"][0]["instance_id"])

        await DB.mutate_user(10, mod_second_dranzer)
        # Player 11 owns only 1 Beyblade
        self._seed_player(11, ["Brave Valkyrie"])

        p10 = await DB.get_user(10)
        self.assertEqual(len(BD.filled_deck_slots(p10)), 1)  # Only Slot 1 in Deck!
        choices10 = BD.selectable_battle_entries(p10)
        names10 = [e["name"] for e in choices10]
        # Equipped Dranzer at index 0, plus modded second Dranzer, Draciel F, Dead Phoenix, Custom, Boss Copy
        self.assertEqual(names10[0], "Dranzer")
        self.assertEqual(names10.count("Dranzer"), 2)
        for expected in ("Draciel F", "Dead Phoenix", "Custom Spark", copy_doc["name"]):
            self.assertIn(expected, names10)

        m10, m11 = _member(10, "BladerA"), _member(11, "BladerB")
        cog = BattleCog(SimpleNamespace(dispatch=lambda *a, **k: None))
        dead_phoenix_idx = next(i for i, e in enumerate(choices10) if e["name"] == "Dead Phoenix")

        # Drive actual ;battle flow: opponent accepts -> BlindDeckPickView dropdown selects Dead Phoenix -> 1 match
        fake_chall = MagicMock()
        fake_chall.accepted = True
        fake_chall.wait = AsyncMock()
        captured = {}

        async def run_and_pick(view_obj):
            selects = [c for c in view_obj.children if isinstance(c, discord.ui.Select)]
            self.assertEqual(len(selects), 1)  # Only m10 has >1 Bey; m11 is auto-locked
            await selects[0].callback(_dummy_interaction(m10, values=[str(dead_phoenix_idx)]))

        async def fake_send(*args, **kwargs):
            msg = MagicMock(edit=AsyncMock())
            vw = kwargs.get("view")
            if isinstance(vw, BlindDeckPickView):
                vw.wait = lambda: run_and_pick(vw)
            return msg

        ctx = SimpleNamespace(
            author=m10,
            channel=MagicMock(guild=None, send=AsyncMock(return_value=MagicMock(edit=AsyncMock()))),
            send=AsyncMock(side_effect=fake_send),
        )
        real_create = BattleSession.create

        async def create_and_finish(*args, **kwargs):
            sess = await real_create(*args, **kwargs)
            captured["session"] = sess
            captured["blade1"] = sess.blades[str(m10.id)]["name"]
            captured["blade2"] = sess.blades[str(m11.id)]["name"]
            # Finish the 1v1 match immediately inside run()
            async def quick_run():
                sess.hp[str(m11.id)] = 0
                await sess._end_battle()
            sess.run = quick_run
            return sess

        with (
            patch("cogs.battle.battle.ChallengeView", return_value=fake_chall),
            patch.object(BattleSession, "create", side_effect=create_and_finish) as mock_create,
            patch("cogs.battle.battle._resolve_dual_special", new=AsyncMock()),
        ):
            await cog.battle.callback(cog, ctx, m11)

        mock_create.assert_awaited_once()
        self.assertEqual(captured["blade1"], "Dead Phoenix")
        self.assertEqual(captured["blade2"], "Brave Valkyrie")
        # Slot 1 primary Bey stays Dranzer; XP went to Dead Phoenix
        after10 = await DB.get_user(10)
        self.assertEqual(after10["active_beyblade"], "Dranzer")
        self.assertGreater((after10.get("bey_progress") or {}).get("Dead Phoenix", {}).get("xp", 0), 0)

    async def test_blind_pick_view_paginates_large_collections_within_discord_limits(self):
        from utils.character_registry import REGISTRY
        all_names = list(REGISTRY.load("bey"))[:30]
        self.assertGreaterEqual(len(all_names), 28)
        self._seed_player(20, all_names)
        self._seed_player(21, all_names[:27])
        p20 = await DB.get_user(20)
        p21 = await DB.get_user(21)
        m20, m21 = _member(20, "CollectorA"), _member(21, "CollectorB")

        c20 = [(i, e) for i, e in enumerate(BD.selectable_battle_entries(p20))]
        c21 = [(i, e) for i, e in enumerate(BD.selectable_battle_entries(p21))]
        view = BlindDeckPickView([(m20, c20), (m21, c21)])

        # Both >25 Beys fit safely inside Discord's 5-row limit (rows 0..3) and <=25 options per Select
        rows_used = {getattr(item, "row", 0) for item in view.children}
        self.assertTrue(rows_used.issubset({0, 1, 2, 3}))
        selects = [c for c in view.children if isinstance(c, discord.ui.Select)]
        self.assertEqual(len(selects), 2)
        self.assertEqual(len(selects[0].options), 25)
        self.assertEqual(len(selects[1].options), 25)

        # Flip m20 to Page 2 via Next button
        next_btn = next(c for c in view.children if isinstance(c, discord.ui.Button) and c.label.endswith("▶") and "CollectorA" in c.label)
        await next_btn.callback(_dummy_interaction(m20))
        self.assertEqual(view.pages[m20.id], 1)
        selects_p2 = [c for c in view.children if isinstance(c, discord.ui.Select)]
        self.assertEqual(len(selects_p2[0].options), len(c20) - 25)

        # Wrong user cannot use someone else's selector
        wrong_inter = _dummy_interaction(m21, values=["0"])
        await selects_p2[0].callback(wrong_inter)
        wrong_inter.response.send_message.assert_awaited_once()
        self.assertNotIn(m20.id, view.picks)

        # Secret lock-in for m20 -> embed does not leak chosen Bey name
        last_val = selects_p2[0].options[-1].value
        inter20 = _dummy_interaction(m20, values=[last_val])
        await selects_p2[0].callback(inter20)
        self.assertEqual(view.picks[m20.id], int(last_val))
        self.assertFalse(view.is_finished())
        emb_text = str(view.build_embed().to_dict())
        self.assertNotIn(c20[int(last_val)][1]["name"], emb_text)

        # m21 locks in -> view stops cleanly
        select21 = [c for c in view.children if isinstance(c, discord.ui.Select) and not c.disabled][0]
        await select21.callback(_dummy_interaction(m21, values=["3"]))
        self.assertEqual(view.picks[m21.id], 3)
        self.assertTrue(view.is_finished())


async def BattleCOG_resolve(profile: dict, slot_entry: dict) -> dict:
    blade, _, _ = BattleCog._resolve_slot_fighter(profile, slot_entry, None)
    return blade


if __name__ == "__main__":
    unittest.main()
