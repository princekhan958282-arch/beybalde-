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
from cogs.battle.constants import BLIND_PICK_TIMEOUT
from cogs.battle.session import BattleSession
from cogs.battle.ui import BlindDeckPickView, PrivateSlotPickView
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
    return SimpleNamespace(user=user, response=resp, followup=followup, data=data, edit_original_response=AsyncMock())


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

        pick_view = BlindDeckPickView(
            [(m1, BD.filled_deck_slots(p1)), (m2, BD.filled_deck_slots(p2))],
            profiles={m1.id: p1, m2.id: p2},
        )
        self.assertGreaterEqual(pick_view.timeout, 45)
        self.assertLessEqual(pick_view.timeout, 60)
        self.assertEqual(pick_view.timeout, BLIND_PICK_TIMEOUT)
        # Single player lock-in -> still waiting for opponent (False), all locked -> True
        self.assertFalse(pick_view.select_slot(m1.id, 2))
        self.assertTrue(pick_view.select_slot(m2.id, 1))
        self.assertTrue(pick_view.is_ready)
        self.assertEqual(pick_view.picks[m1.id], 2)
        self.assertEqual(pick_view.picks[m2.id], 1)

        # Timeout cancels cleanly without auto-picking or revealing locked player's Bey
        timeout_view = BlindDeckPickView(
            [(m1, BD.filled_deck_slots(p1)), (m2, BD.filled_deck_slots(p2))],
            profiles={m1.id: p1, m2.id: p2},
        )
        timeout_view.select_slot(m1.id, 1)  # Draciel F
        await timeout_view.on_timeout()
        self.assertTrue(timeout_view.timed_out)
        self.assertTrue(timeout_view.cancelled)
        self.assertFalse(timeout_view.is_ready)
        self.assertEqual(timeout_view.picks[m1.id], 1)
        self.assertNotIn(m2.id, timeout_view.picks)
        timeout_text = str(timeout_view.build_timeout_embed().to_dict())
        self.assertNotIn("Draciel F", timeout_text)

        # Gate rejects <3 deck slots for ;rivalbattle (3v3), while ;battle (1v1) allows >=1 equipped Beyblade and rejects 0/3
        self._seed_player(3, ["Dranzer", "Draciel F"])
        await DB.mutate_user(3, lambda p: BD.set_deck_slot(p, 1, bey_name="Draciel F"))
        self._seed_player(4, [])
        cog = BattleCog(SimpleNamespace(dispatch=lambda *a, **k: None))
        ctx_short_3v3 = SimpleNamespace(author=_member(3, "Max"), channel=MagicMock(guild=None), send=AsyncMock())
        await cog.rivalbattle.callback(cog, ctx_short_3v3, m2)
        self.assertIn("all 3 Deck Slots", ctx_short_3v3.send.call_args.args[0])
        self.assertEqual(cog.battle.name, "battle")

        m4 = _member(4, "EmptyDeck")
        ctx_empty_1v1_a = SimpleNamespace(author=m4, channel=MagicMock(guild=None), send=AsyncMock())
        await cog.battle.callback(cog, ctx_empty_1v1_a, m2)
        self.assertIn("1 Beyblade equipped", ctx_empty_1v1_a.send.call_args.args[0])

        ctx_empty_1v1_b = SimpleNamespace(author=m1, channel=MagicMock(guild=None), send=AsyncMock())
        await cog.battle.callback(cog, ctx_empty_1v1_b, m4)
        self.assertIn("1 Beyblade equipped", ctx_empty_1v1_b.send.call_args.args[0])

        # With a 1-slot player and a 2-slot player, 1v1 ;battle invokes BlindDeckPickView cleanly
        self._seed_player(5, ["Dranzer"])
        m5 = _member(5, "SoloBey")
        ctx_solo_1v1 = SimpleNamespace(author=m5, channel=MagicMock(guild=None, send=AsyncMock()), send=AsyncMock(return_value=MagicMock(edit=AsyncMock())))
        fake_chall = MagicMock()
        fake_chall.accepted = True
        fake_chall.wait = AsyncMock()
        fake_pick = MagicMock()
        fake_pick.picks = {m5.id: 0, 3: 1}
        fake_pick.is_ready = True
        fake_pick.wait = AsyncMock()
        fake_sess = MagicMock()
        fake_sess.run = AsyncMock()
        with (
            patch("cogs.battle.battle.ChallengeView", return_value=fake_chall),
            patch("cogs.battle.battle.BlindDeckPickView", return_value=fake_pick) as mock_pick_cls,
            patch.object(BattleSession, "create", new=AsyncMock(return_value=fake_sess)),
            patch("cogs.battle.battle._resolve_dual_special", new=AsyncMock()),
        ):
            await cog.battle.callback(cog, ctx_solo_1v1, _member(3, "Max"))
            self.assertTrue(mock_pick_cls.called)
            fake_sess.run.assert_awaited_once()
        # Verify real BlindDeckPickView renders 1-slot PrivateSlotPickView cleanly
        p5 = await DB.get_user(5)
        solo_view = BlindDeckPickView([(m5, BD.filled_deck_slots(p5)), (m2, BD.filled_deck_slots(p2))], profiles={m5.id: p5, m2.id: p2})
        solo_priv_emb = solo_view.build_private_embed(m5)
        self.assertIn("Confirm your equipped Beyblade", solo_priv_emb.description)
        self.assertEqual(len(solo_view.build_private_view(m5).buttons_by_slot), 1)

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

        # InventoryView shows deck badges and Slot 2 / Slot 3 actions on Bey detail
        inv = await InventoryView.create(m1, m1)
        dragoon_item = next(it for it in inv._cache["bey"] if it["name"] == "Dead Phoenix")
        inv.detail = dragoon_item
        inv._rebuild()
        actions = inv.children[0]
        labels = [o.label for o in actions.options]
        self.assertTrue(any("Slot 2" in lbl for lbl in labels))
        self.assertTrue(any("Slot 3" in lbl for lbl in labels))

        # Equip Dead Phoenix into Slot 3 via InventoryView callback
        interaction = _dummy_interaction(m1, values=["slot3"])
        acknowledged = False

        async def defer_update():
            nonlocal acknowledged
            acknowledged = True

        interaction.response.defer.side_effect = defer_update
        interaction.response.is_done = lambda: acknowledged
        interaction.edit_original_response = AsyncMock()
        await actions.callback(interaction)
        interaction.response.defer.assert_awaited_once()
        interaction.edit_original_response.assert_awaited_once()
        interaction.response.edit_message.assert_not_awaited()
        p1_after = await DB.get_user(1)
        self.assertEqual(BD.get_deck_slots(p1_after)[2]["name"], "Dead Phoenix")

    async def test_blind_pick_acknowledges_before_expensive_preview_and_computes_once(self):
        import threading
        self._seed_player(70, ["Dranzer"] + ["Victory Valkyrie"] * 57)
        p = await DB.get_user(70)
        m = _member(70, "SlowInventory")
        view = BlindDeckPickView([(m, BD.filled_deck_slots(p))], profiles={m.id:p})
        choose = next(c for c in view.children if c.label == "Choose Beyblade")
        inter = _dummy_interaction(m)
        inter.edit_original_response = AsyncMock()
        event_loop_thread = threading.get_ident()
        render_calls = []
        original = view._slot_previews_for

        def render(uid):
            render_calls.append((inter.response.defer.await_count, threading.get_ident()))
            return original(uid)

        with patch.object(view, "_slot_previews_for", side_effect=render):
            await choose.callback(inter)
        inter.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        inter.edit_original_response.assert_awaited_once()
        self.assertEqual(len(render_calls), 1)
        self.assertEqual(render_calls[0][0], 1, "Must acknowledge before building any fighter stats")
        self.assertNotEqual(render_calls[0][1], event_loop_thread, "Preview must not block Discord's event loop")
        self.assertNotIn("view", inter.response.send_message.call_args.kwargs if inter.response.send_message.called else {})
        self.assertIsInstance(inter.edit_original_response.call_args.kwargs["view"], PrivateSlotPickView)

    async def test_blind_pick_repeated_clicks_share_preview_and_keep_it_private(self):
        import asyncio, time
        self._seed_player(71, ["Dranzer","Draciel F","Dead Phoenix"]+["Victory Valkyrie"]*1997)
        await DB.mutate_user(71, lambda p:(BD.set_deck_slot(p,1,bey_name="Draciel F"),BD.set_deck_slot(p,2,bey_name="Dead Phoenix")))
        p = await DB.get_user(71)
        m = _member(71, "LargeInventory")
        view = BlindDeckPickView([(m, BD.filled_deck_slots(p))], profiles={m.id:p})
        choose = next(c for c in view.children if c.label == "Choose Beyblade")
        first, second = _dummy_interaction(m), _dummy_interaction(m)
        original = view._slot_previews_for
        calls = []
        def slow_preview(uid):
            calls.append(uid)
            time.sleep(.05)
            return original(uid)
        with patch.object(view, "_slot_previews_for", side_effect=slow_preview):
            await asyncio.gather(choose.callback(first), choose.callback(second))
        self.assertEqual(calls, [m.id])
        for inter in (first, second):
            inter.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
            for name in ("Dranzer","Draciel F","Dead Phoenix"):
                self.assertIn(name, str(inter.edit_original_response.call_args.kwargs["embed"].to_dict()))
            self.assertIsInstance(inter.edit_original_response.call_args.kwargs["view"], PrivateSlotPickView)
            inter.response.send_message.assert_not_awaited()

    async def test_blind_pick_expired_interaction_no_render_and_retry_works(self):
        self._seed_player(72, ["Dranzer"])
        p = await DB.get_user(72)
        m = _member(72, "Retry")
        view = BlindDeckPickView([(m, BD.filled_deck_slots(p))], profiles={m.id:p})
        choose = next(c for c in view.children if c.label == "Choose Beyblade")
        expired = _dummy_interaction(m)
        expired.response.defer.side_effect = discord.NotFound(
            SimpleNamespace(status=404, reason="Not Found"),
            {"code":10062, "message":"Unknown interaction"})
        with patch.object(view, "_slot_previews_for", wraps=view._slot_previews_for) as render:
            await choose.callback(expired)
            render.assert_not_called()
            retry = _dummy_interaction(m)
            await choose.callback(retry)
            self.assertEqual(render.call_count,1)
            retry.edit_original_response.assert_awaited_once()
        self.assertFalse(view.cancelled)

    async def test_blind_pick_preview_timeout_preserves_privacy_and_cancels(self):
        import asyncio
        self._seed_player(73, ["Dranzer"])
        p = await DB.get_user(73)
        m = _member(73,"Timeout")
        view = BlindDeckPickView([(m,BD.filled_deck_slots(p))],profiles={m.id:p})
        entered, release = asyncio.Event(), asyncio.Event()
        async def slow(_uid):
            entered.set()
            await release.wait()
            return view._slot_previews_for(m.id)
        choose = next(c for c in view.children if c.label == "Choose Beyblade")
        inter = _dummy_interaction(m)
        with patch.object(view, "_previews_for", side_effect=slow):
            task = asyncio.create_task(choose.callback(inter))
            await entered.wait()
            inter.response.defer.assert_awaited_once_with(ephemeral=True,thinking=True)
            await view.mark_timed_out()
            release.set()
            await task
        self.assertIn("timed out", inter.edit_original_response.call_args.kwargs["content"])
        self.assertNotIn("view", inter.edit_original_response.call_args.kwargs)

    async def test_1v1_blind_3slot_ephemeral_ui_reveal_and_launch(self):
        copy_doc = BC_BOSS.roll_copy(BI_BOSS.REGISTRY["drakos"], rng=random.Random(23))
        self._seed_player(
            10,
            ["Dranzer", "Draciel F", "Dead Phoenix"],
            custom=_make_custom("Custom Spark"),
            boss_copies=[copy_doc],
        )
        self._seed_player(11, ["Brave Valkyrie", "Vanish Fafnir", "Bloody Longinus"])

        await DB.mutate_user(10, lambda p: (
            BD.set_deck_slot(p, 1, bey_name="Draciel F"),
            BD.set_deck_slot(p, 2, bey_name="Dead Phoenix"),
        ))
        await DB.mutate_user(11, lambda p: (
            BD.set_deck_slot(p, 1, bey_name="Vanish Fafnir"),
            BD.set_deck_slot(p, 2, bey_name="Bloody Longinus"),
        ))

        m10, m11 = _member(10, "BladerA"), _member(11, "BladerB")
        bystander = _member(99, "Spectator")
        cog = BattleCog(SimpleNamespace(dispatch=lambda *a, **k: None))

        fake_chall = MagicMock()
        fake_chall.accepted = True
        fake_chall.wait = AsyncMock()
        captured: dict = {}
        sent_embeds: list[discord.Embed] = []
        public_edits: list[dict] = []

        async def drive_blind_pick(view_obj: BlindDeckPickView):
            # Initial public status embed shows Choosing... ⏳ for both and hides Bey names
            init_dict = view_obj.build_embed().to_dict()
            init_fields = {f["name"]: f["value"] for f in init_dict["fields"]}
            self.assertEqual(init_fields[m10.display_name], "Choosing... ⏳")
            self.assertEqual(init_fields[m11.display_name], "Choosing... ⏳")
            for hidden_name in ("Dranzer", "Draciel F", "Dead Phoenix", "Brave Valkyrie", "Vanish Fafnir", "Bloody Longinus"):
                self.assertNotIn(hidden_name, str(init_dict))

            choose_btn = next(
                c for c in view_obj.children
                if isinstance(c, discord.ui.Button) and c.label == "Choose Beyblade"
            )
            self.assertEqual(choose_btn.style, discord.ButtonStyle.primary)

            # Non-participant cannot click Choose Beyblade
            bystander_inter = _dummy_interaction(bystander)
            await choose_btn.callback(bystander_inter)
            bystander_inter.response.send_message.assert_awaited_once()
            self.assertTrue(bystander_inter.response.send_message.call_args.kwargs["ephemeral"])
            self.assertNotIn("view", bystander_inter.response.send_message.call_args.kwargs)

            # Active players cannot be challenged again while picking
            self.assertIn(m10.id, cog.pending_picks)
            self.assertIn(m11.id, cog.pending_picks)
            ctx_dup = SimpleNamespace(author=bystander, channel=MagicMock(guild=None), send=AsyncMock())
            await cog.battle.callback(cog, ctx_dup, m10)
            self.assertIn("already in an active battle", ctx_dup.send.call_args.args[0])

            # Player 10 opens private ephemeral UI
            p10_open = _dummy_interaction(m10)
            await choose_btn.callback(p10_open)
            p10_open.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
            p10_kw = p10_open.edit_original_response.call_args.kwargs
            priv10_embed: discord.Embed = p10_kw["embed"]
            priv10_view: PrivateSlotPickView = p10_kw["view"]
            priv10_text = str(priv10_embed.to_dict())
            for expected in ("Dranzer", "Draciel F", "Dead Phoenix", "HP", "ATK", "DEF", "STA"):
                self.assertIn(expected, priv10_text)
            btn_labels_10 = [c.label for c in priv10_view.children if isinstance(c, discord.ui.Button)]
            self.assertEqual(btn_labels_10, [
                "Slot 1: Dranzer",
                "Slot 2: Draciel F",
                "Slot 3: Dead Phoenix",
            ])

            # Player 10 locks in Slot 3 (Dead Phoenix)
            p10_pick = _dummy_interaction(m10)
            await priv10_view.children[2].callback(p10_pick)
            p10_pick.response.edit_message.assert_awaited_once()
            edit10_kw = p10_pick.response.edit_message.call_args.kwargs
            self.assertIn("Locked in: **Dead Phoenix** ✅", edit10_kw["content"])
            self.assertTrue(all(b.disabled for b in priv10_view.children))

            # Public status embed updated m10 -> Ready ✅, m11 -> Choosing... ⏳, still NO Bey name leaked
            self.assertGreaterEqual(len(public_edits), 1)
            mid_dict = public_edits[-1]["embed"].to_dict()
            mid_fields = {f["name"]: f["value"] for f in mid_dict["fields"]}
            self.assertEqual(mid_fields[m10.display_name], "Ready ✅")
            self.assertEqual(mid_fields[m11.display_name], "Choosing... ⏳")
            self.assertNotIn("Dead Phoenix", str(mid_dict))
            self.assertIs(public_edits[-1]["view"], view_obj)

            # Clicking Choose Beyblade again after lock-in stays blocked/private
            p10_reopen = _dummy_interaction(m10)
            await choose_btn.callback(p10_reopen)
            self.assertTrue(p10_reopen.response.send_message.call_args.kwargs["ephemeral"])
            self.assertNotIn("view", p10_reopen.response.send_message.call_args.kwargs)

            # Player 11 opens private ephemeral UI and locks in Slot 2 (Vanish Fafnir)
            p11_open = _dummy_interaction(m11)
            await choose_btn.callback(p11_open)
            p11_open.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
            p11_kw = p11_open.edit_original_response.call_args.kwargs
            priv11_view: PrivateSlotPickView = p11_kw["view"]
            self.assertEqual(
                [c.label for c in priv11_view.children if isinstance(c, discord.ui.Button)],
                ["Slot 1: Brave Valkyrie", "Slot 2: Vanish Fafnir", "Slot 3: Bloody Longinus"],
            )
            p11_pick = _dummy_interaction(m11)
            await priv11_view.children[1].callback(p11_pick)
            self.assertIn("Locked in: **Vanish Fafnir** ✅", p11_pick.response.edit_message.call_args.kwargs["content"])
            self.assertTrue(all(b.disabled for b in priv11_view.children))
            self.assertTrue(view_obj.is_ready)

        async def fake_send(*args, **kwargs):
            if kwargs.get("embed") is not None:
                sent_embeds.append(kwargs["embed"])

            async def track_edit(*ea, **ek):
                public_edits.append(ek)

            msg = MagicMock(edit=AsyncMock(side_effect=track_edit))
            vw = kwargs.get("view")
            if isinstance(vw, BlindDeckPickView):
                vw.wait = lambda: drive_blind_pick(vw)
            return msg

        ctx = SimpleNamespace(
            author=m10,
            channel=MagicMock(guild=None, send=AsyncMock(return_value=MagicMock(edit=AsyncMock()))),
            send=AsyncMock(side_effect=fake_send),
        )
        real_create = BattleSession.create

        async def create_and_finish(*args, **kwargs):
            sess = await real_create(*args, **kwargs)
            captured["blade1"] = sess.blades[str(m10.id)]["name"]
            captured["blade2"] = sess.blades[str(m11.id)]["name"]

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
        self.assertEqual(captured["blade2"], "Vanish Fafnir")
        # Public VS reveal embed revealed both selected Beys simultaneously
        vs_dict = sent_embeds[-1].to_dict()
        self.assertIn("Dead Phoenix", str(vs_dict))
        self.assertIn("Vanish Fafnir", str(vs_dict))
        # Bench slots remain untouched in DB; Slot 1 primary Bey stays Dranzer; XP went to Dead Phoenix
        after10 = await DB.get_user(10)
        self.assertEqual(after10["active_beyblade"], "Dranzer")
        self.assertEqual([s["name"] for s in BD.get_deck_slots(after10)], ["Dranzer", "Draciel F", "Dead Phoenix"])
        self.assertGreater((after10.get("bey_progress") or {}).get("Dead Phoenix", {}).get("xp", 0), 0)
        self.assertFalse(cog.pending_picks)
        self.assertFalse(cog.active_battles)

    async def test_1v1_blind_pick_timeout_cancels_cleanly_and_hides_locked_pick(self):
        self._seed_player(20, ["Dranzer", "Draciel F", "Dead Phoenix"])
        self._seed_player(21, ["Brave Valkyrie", "Vanish Fafnir", "Bloody Longinus"])
        await DB.mutate_user(20, lambda p: (BD.set_deck_slot(p, 1, bey_name="Draciel F"), BD.set_deck_slot(p, 2, bey_name="Dead Phoenix")))
        await DB.mutate_user(21, lambda p: (BD.set_deck_slot(p, 1, bey_name="Vanish Fafnir"), BD.set_deck_slot(p, 2, bey_name="Bloody Longinus")))

        m20, m21 = _member(20, "Tyson20"), _member(21, "Kai21")
        cog = BattleCog(SimpleNamespace(dispatch=lambda *a, **k: None))
        fake_chall = MagicMock(accepted=True, wait=AsyncMock())
        public_edits: list[dict] = []
        late_priv: dict = {}

        async def simulate_partial_timeout(view_obj: BlindDeckPickView):
            choose_btn = next(
                c for c in view_obj.children
                if isinstance(c, discord.ui.Button) and c.label == "Choose Beyblade"
            )
            # m20 locks in Slot 2 (Draciel F)
            open20 = _dummy_interaction(m20)
            await choose_btn.callback(open20)
            priv20: PrivateSlotPickView = open20.edit_original_response.call_args.kwargs["view"]
            await priv20.children[1].callback(_dummy_interaction(m20))

            # m21 opens menu but fails to pick before timeout
            open21 = _dummy_interaction(m21)
            await choose_btn.callback(open21)
            late_priv["view"] = open21.edit_original_response.call_args.kwargs["view"]

            await view_obj.on_timeout()

            # Clicking after timeout notifies cleanly and disables buttons without locking in
            late_click = _dummy_interaction(m21)
            await late_priv["view"].children[0].callback(late_click)
            self.assertIn("timed out", late_click.response.edit_message.call_args.kwargs["content"].lower())
            self.assertTrue(all(b.disabled for b in late_priv["view"].children))

        async def fake_send(*args, **kwargs):
            async def track_edit(*ea, **ek):
                public_edits.append(ek)

            msg = MagicMock(edit=AsyncMock(side_effect=track_edit))
            vw = kwargs.get("view")
            if isinstance(vw, BlindDeckPickView):
                vw.wait = lambda: simulate_partial_timeout(vw)
            return msg

        ctx = SimpleNamespace(
            author=m20,
            channel=MagicMock(guild=None, send=AsyncMock()),
            send=AsyncMock(side_effect=fake_send),
        )
        with (
            patch("cogs.battle.battle.ChallengeView", return_value=fake_chall),
            patch.object(BattleSession, "create", new=AsyncMock()) as mock_create,
        ):
            await cog.battle.callback(cog, ctx, m21)

        mock_create.assert_not_awaited()
        self.assertFalse(cog.pending_picks)
        self.assertFalse(cog.active_battles)
        last_edit = public_edits[-1]
        self.assertIsNone(last_edit["view"])
        timeout_dict = last_edit["embed"].to_dict()
        self.assertIn("Cancelled", timeout_dict["title"])
        self.assertNotIn("Draciel F", str(timeout_dict))

    async def test_1v1_fixed_bey_level_disables_boss_copy_slot_only(self):
        copy_doc = BC_BOSS.roll_copy(BI_BOSS.REGISTRY["drakos"], rng=random.Random(31))
        self._seed_player(30, ["Dranzer", "Draciel F"], boss_copies=[copy_doc])
        self._seed_player(31, ["Brave Valkyrie", "Vanish Fafnir", "Bloody Longinus"])
        await DB.mutate_user(30, lambda p: (
            BD.set_deck_slot(p, 1, bey_name="Draciel F"),
            BD.set_deck_slot(p, 2, copy_id=copy_doc["id"]),
        ))
        await DB.mutate_user(31, lambda p: (
            BD.set_deck_slot(p, 1, bey_name="Vanish Fafnir"),
            BD.set_deck_slot(p, 2, bey_name="Bloody Longinus"),
        ))

        p30, p31 = await DB.get_user(30), await DB.get_user(31)
        m30, m31 = _member(30, "CopyOwner"), _member(31, "Rival")
        view = BlindDeckPickView(
            [(m30, BD.filled_deck_slots(p30)), (m31, BD.filled_deck_slots(p31))],
            profiles={m30.id: p30, m31.id: p31},
            bey_level=50,
        )
        priv30 = view.build_private_view(m30)
        self.assertFalse(priv30.buttons_by_slot[0].disabled)
        self.assertFalse(priv30.buttons_by_slot[1].disabled)
        self.assertTrue(priv30.buttons_by_slot[2].disabled)
        emb30_text = str(view.build_private_embed(m30).to_dict())
        self.assertIn("Lv.50", emb30_text)
        self.assertIn("Boss Copy", emb30_text)

    async def test_1v1_ranked_blind_pick_guards_spin_and_battlereset(self):
        from cogs.admin.actions import ActionCtx, _battlereset

        self._seed_player(40, ["Dranzer", "Draciel F", "Dead Phoenix"])
        self._seed_player(41, ["Brave Valkyrie", "Vanish Fafnir", "Bloody Longinus"])
        await DB.mutate_user(40, lambda p: (BD.set_deck_slot(p, 1, bey_name="Draciel F"), BD.set_deck_slot(p, 2, bey_name="Dead Phoenix")))
        await DB.mutate_user(41, lambda p: (BD.set_deck_slot(p, 1, bey_name="Vanish Fafnir"), BD.set_deck_slot(p, 2, bey_name="Bloody Longinus")))

        m40, m41 = _member(40, "RankedA"), _member(41, "RankedB")
        cog = BattleCog(SimpleNamespace(dispatch=lambda *a, **k: None))

        # 1) Ranked 1v1 end-to-end through BlindDeckPickView -> VS reveal -> _run_ranked_match
        fake_chall = MagicMock(accepted=True, wait=AsyncMock())
        sent_embeds: list[discord.Embed] = []
        ranked_calls: list[dict] = []

        async def drive_ranked_pick(view_obj: BlindDeckPickView):
            choose_btn = next(c for c in view_obj.children if isinstance(c, discord.ui.Button) and c.label == "Choose Beyblade")
            # Verify spin_direction appears in private preview for left-spin Vanish Fafnir
            o41 = _dummy_interaction(m41)
            await choose_btn.callback(o41)
            self.assertIn("LEFT-Spin", str(o41.edit_original_response.call_args.kwargs["embed"].to_dict()))
            priv41: PrivateSlotPickView = o41.edit_original_response.call_args.kwargs["view"]
            await priv41.children[1].callback(_dummy_interaction(m41))  # Vanish Fafnir (Slot 2)

            o40 = _dummy_interaction(m40)
            await choose_btn.callback(o40)
            priv40: PrivateSlotPickView = o40.edit_original_response.call_args.kwargs["view"]
            await priv40.children[2].callback(_dummy_interaction(m40))  # Dead Phoenix (Slot 3)

        async def fake_send(*args, **kwargs):
            if kwargs.get("embed") is not None:
                sent_embeds.append(kwargs["embed"])
            msg = MagicMock(edit=AsyncMock())
            vw = kwargs.get("view")
            if isinstance(vw, BlindDeckPickView):
                vw.wait = lambda: drive_ranked_pick(vw)
            return msg

        async def fake_ranked(ctx_arg, opp_arg, b1, b2, *, profiles=None):
            ranked_calls.append({"b1": b1["name"], "b2": b2["name"], "profiles": profiles})

        ctx_rk = SimpleNamespace(author=m40, channel=MagicMock(guild=None), send=AsyncMock(side_effect=fake_send))
        with (
            patch("cogs.battle.battle.ChallengeView", return_value=fake_chall),
            patch.object(cog, "_run_ranked_match", side_effect=fake_ranked),
            patch("cogs.battle.battle._resolve_dual_special", new=AsyncMock()),
        ):
            await cog.battle.callback(cog, ctx_rk, m41, mode="ranked")

        self.assertEqual(len(ranked_calls), 1)
        self.assertEqual(ranked_calls[0]["b1"], "Dead Phoenix")
        self.assertEqual(ranked_calls[0]["b2"], "Vanish Fafnir")
        self.assertEqual(ranked_calls[0]["profiles"][str(m40.id)]["active_beyblade"], "Dead Phoenix")
        self.assertEqual(ranked_calls[0]["profiles"][str(m41.id)]["active_beyblade"], "Vanish Fafnir")
        vs_text = str(sent_embeds[-1].to_dict())
        self.assertIn("RANKED", vs_text)
        self.assertIn("Dead Phoenix", vs_text)
        self.assertIn("Vanish Fafnir", vs_text)
        self.assertFalse(cog.pending_picks)

        # 2) Post-accept double-booking guard if player enters another battle during ChallengeView.wait
        async def mark_busy_during_wait():
            cog.pending_picks.add(m40.id)

        chall_busy = MagicMock(accepted=True, wait=AsyncMock(side_effect=mark_busy_during_wait))
        ctx_busy = SimpleNamespace(author=m40, channel=MagicMock(guild=None), send=AsyncMock(return_value=MagicMock(edit=AsyncMock())))
        with (
            patch("cogs.battle.battle.ChallengeView", return_value=chall_busy),
            patch("cogs.battle.battle.BlindDeckPickView") as mock_pick_cls,
        ):
            await cog.battle.callback(cog, ctx_busy, m41)
        mock_pick_cls.assert_not_called()
        self.assertIn("another active battle", ctx_busy.send.call_args.args[0])

        # Verify battlereset clears stuck pending_picks
        bot_stub = SimpleNamespace(get_cog=lambda name: cog if name == "Battle" else None)
        res = await _battlereset(ActionCtx(bot=bot_stub, invoker=m40, invoker_id=m40.id))
        self.assertTrue(res.ok)
        self.assertIn("**1** battle slot", res.message)
        self.assertFalse(cog.pending_picks)

        # 3) Post-accept stale-deck guard if opponent loses all equipped Beyblades before accepting
        async def clear_all_slots_during_wait():
            await DB.mutate_user(41, lambda p: p.update({
                "active_beyblade": None,
                "active_bey_instance": None,
                "active_boss_copy_id": None,
                "active_custom_bey": None,
                "equipped_deck": [None, None, None],
            }))

        chall_stale = MagicMock(accepted=True, wait=AsyncMock(side_effect=clear_all_slots_during_wait))
        ctx_stale = SimpleNamespace(author=m40, channel=MagicMock(guild=None), send=AsyncMock(return_value=MagicMock(edit=AsyncMock())))
        with (
            patch("cogs.battle.battle.ChallengeView", return_value=chall_stale),
            patch("cogs.battle.battle.BlindDeckPickView") as mock_pick_cls,
        ):
            await cog.battle.callback(cog, ctx_stale, m41)
        mock_pick_cls.assert_not_called()
        self.assertIn("1 Beyblade equipped", ctx_stale.send.call_args.args[0])

        # 4) Timeout finishes editing under _edit_lock before waking waiter
        await DB.mutate_user(41, lambda p: (
            BD.set_deck_slot(p, 0, bey_name="Brave Valkyrie"),
            BD.set_deck_slot(p, 1, bey_name="Vanish Fafnir"),
            BD.set_deck_slot(p, 2, bey_name="Bloody Longinus"),
        ))
        p40, p41 = await DB.get_user(40), await DB.get_user(41)
        lock_view = BlindDeckPickView(
            [(m40, BD.filled_deck_slots(p40)), (m41, BD.filled_deck_slots(p41))],
            profiles={m40.id: p40, m41.id: p41},
        )
        edit_started = asyncio.Event()
        release_edit = asyncio.Event()

        async def slow_edit(*a, **k):
            edit_started.set()
            await release_edit.wait()

        lock_view.message = MagicMock(edit=AsyncMock(side_effect=slow_edit))
        lock_view.select_slot(m40.id, 0)
        sync_task = asyncio.create_task(lock_view.sync_public_message())
        await edit_started.wait()
        timeout_task = asyncio.create_task(lock_view.on_timeout())
        await asyncio.sleep(0)
        # While sync_public_message holds _edit_lock, wait() must NOT wake before timeout edit completes
        self.assertFalse(lock_view.is_finished())
        release_edit.set()
        await asyncio.gather(sync_task, timeout_task)
        self.assertTrue(lock_view.is_finished())
        self.assertTrue(lock_view._timeout_edited)

    async def test_1v1_race_guard_ring_parts_stat_parity_and_listbattles(self):
        from cogs.admin.actions import ActionCtx, _battlereset, _listbattles
        from cogs.battle.ui import resolve_slot_display

        copy_nem = BC_BOSS.roll_copy(BI_BOSS.REGISTRY["nemesis"], rng=random.Random(41))
        self._seed_player(
            50,
            ["Dranzer", "Spriggan Requiem", "Brave Valkyrie"],
            custom=_make_custom("Custom Bolt"),
            boss_copies=[copy_nem],
        )
        self._seed_player(51, ["Draciel F", "Dead Phoenix", "Vanish Fafnir"])
        self._seed_player(52, ["Brave Valkyrie", "Vanish Fafnir", "Bloody Longinus"])

        await DB.mutate_user(50, lambda p: (
            p.setdefault("parts", []).append("Omega Blaze Ring"),
            p.setdefault("equipped_parts", []).append("Omega Blaze Ring"),
            p.setdefault("mastery", {}).update({"Spriggan Requiem": {"xp": 1000}}),
            BD.set_deck_slot(p, 1, bey_name="Spriggan Requiem"),
            BD.set_deck_slot(p, 2, copy_id=copy_nem["id"]),
        ))
        await DB.mutate_user(51, lambda p: (
            BD.set_deck_slot(p, 1, bey_name="Dead Phoenix"),
            BD.set_deck_slot(p, 2, bey_name="Vanish Fafnir"),
        ))
        await DB.mutate_user(52, lambda p: (
            BD.set_deck_slot(p, 1, bey_name="Vanish Fafnir"),
            BD.set_deck_slot(p, 2, bey_name="Bloody Longinus"),
        ))

        m50, m51, m52 = _member(50, "Alice"), _member(51, "Bob"), _member(52, "Charlie")

        # 1) Ring accessory preservation & resolve_slot_display parity vs BattleSession
        p50 = await DB.get_user(50)
        for slot_idx, entry in BD.filled_deck_slots(p50):
            info = resolve_slot_display(p50, entry)
            blade, scoped, _ = BattleCog._resolve_slot_fighter(p50, entry, None)
            if entry["kind"] == "instance":
                self.assertIn("Omega Blaze Ring", scoped["equipped_parts"])
                self.assertIn("Omega Blaze Ring", info["parts"])
            sess = await BattleSession.create(
                bot=SimpleNamespace(dispatch=lambda *a, **k: None),
                channel=MagicMock(guild=None, send=AsyncMock()),
                p1=m50,
                p2=m51,
                blade1=blade,
                blade2=copy.deepcopy(blade),
                avatars_enabled=False,
                profiles={str(m50.id): scoped, str(m51.id): scoped},
            )
            self.assertEqual(info["max_hp"], sess.max_hp_per_player[str(m50.id)], msg=entry["name"])
            self.assertEqual(info["atk"], round(sess.battle_stats[str(m50.id)]["attack"]), msg=entry["name"])
            self.assertEqual(info["def_"], round(sess.battle_stats[str(m50.id)]["defense"]), msg=entry["name"])
            self.assertEqual(info["sta"], round(sess.battle_stats[str(m50.id)]["stamina"]), msg=entry["name"])
            self.assertEqual(info["spc"], sess.special_stats[str(m50.id)], msg=entry["name"])

        # 2) Concurrent post-accept race: two open ChallengeViews accept back-to-back across await get_user
        cog = BattleCog(SimpleNamespace(dispatch=lambda *a, **k: None))
        real_get_user = DB.get_user
        ab_loading = asyncio.Event()
        release_ab = asyncio.Event()
        both_accepted = asyncio.Event()
        async def paused_get_user(uid: int):
            if both_accepted.is_set() and not ab_loading.is_set():
                ab_loading.set()
                await release_ab.wait()
            return await real_get_user(uid)

        async def fast_blind_pick(view_obj: BlindDeckPickView):
            view_obj.select_slot(m50.id, 0)
            view_obj.select_slot(m51.id, 0)

        async def fake_send(*args, **kwargs):
            vw = kwargs.get("view")
            msg = MagicMock(edit=AsyncMock())
            if isinstance(vw, BlindDeckPickView):
                vw.wait = lambda: fast_blind_pick(vw)
            return msg

        ab_in_wait = asyncio.Event()
        ac_in_wait = asyncio.Event()

        async def wait_ab():
            ab_in_wait.set()
            await both_accepted.wait()

        async def wait_ac():
            ac_in_wait.set()
            await ab_loading.wait()

        chall_ab = MagicMock(accepted=True, wait=AsyncMock(side_effect=wait_ab))
        chall_ac = MagicMock(accepted=True, wait=AsyncMock(side_effect=wait_ac))
        ctx_ab = SimpleNamespace(author=m50, channel=MagicMock(guild=None, send=AsyncMock()), send=AsyncMock(side_effect=fake_send))
        ctx_ac = SimpleNamespace(author=m50, channel=MagicMock(guild=None, send=AsyncMock()), send=AsyncMock(side_effect=fake_send))

        sess_mock = MagicMock(run=AsyncMock())
        with (
            patch("cogs.battle.battle.ChallengeView", side_effect=[chall_ab, chall_ac]),
            patch("cogs.battle.battle.get_user", side_effect=paused_get_user),
            patch.object(BattleSession, "create", new=AsyncMock(return_value=sess_mock)) as mock_create,
            patch("cogs.battle.battle._resolve_dual_special", new=AsyncMock()),
        ):
            task_ab = asyncio.create_task(cog.battle.callback(cog, ctx_ab, m51))
            task_ac = asyncio.create_task(cog.battle.callback(cog, ctx_ac, m52))
            await asyncio.gather(ab_in_wait.wait(), ac_in_wait.wait())
            both_accepted.set()
            await ab_loading.wait()
            await asyncio.sleep(0)
            release_ab.set()
            await asyncio.gather(task_ab, task_ac)

        self.assertEqual(mock_create.await_count, 1)
        self.assertIn("entered another active battle", ctx_ac.send.call_args.args[0])
        self.assertFalse(cog.pending_picks)

        # 3) rivalbattle rejects accept if player is already in pending_picks + listbattles shows pending_picks
        cog.pending_picks.add(m50.id)
        bot_stub = SimpleNamespace(get_cog=lambda name: cog if name == "Battle" else None)
        lst = await _listbattles(ActionCtx(bot=bot_stub, invoker=m50, invoker_id=m50.id))
        self.assertTrue(lst.ok and lst.embed is not None)
        self.assertIn(str(m50.id), lst.embed.description)

        async def occupy_before_3v3_accept():
            cog.pending_picks.add(m50.id)

        cog.pending_picks.discard(m50.id)
        chall_3v3 = MagicMock(accepted=True, wait=AsyncMock(side_effect=occupy_before_3v3_accept))
        ctx_3v3 = SimpleNamespace(author=m50, channel=MagicMock(guild=None), send=AsyncMock(return_value=MagicMock(edit=AsyncMock())))
        with (
            patch("cogs.battle.battle.ChallengeView", return_value=chall_3v3),
            patch.object(cog, "_run_rival_match", new=AsyncMock()) as mock_rival,
        ):
            await cog.rivalbattle.callback(cog, ctx_3v3, m51)
        mock_rival.assert_not_awaited()
        self.assertIn("another active battle", ctx_3v3.send.call_args.args[0])
        await _battlereset(ActionCtx(bot=bot_stub, invoker=m50, invoker_id=m50.id))


async def BattleCOG_resolve(profile: dict, slot_entry: dict) -> dict:
    blade, _, _ = BattleCog._resolve_slot_fighter(profile, slot_entry, None)
    return blade


if __name__ == "__main__":
    unittest.main()
