"""Top.gg automatic payouts: mocked HTTP/Discord, real SQLite profile storage."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord

from cogs import vote
from cogs.events import christmas_core as xmas
from utils import database as DB
from utils.userstore import UserStore
from utils.vote_rewards import (
    K_LAST_CLAIM, K_LAST_VOTE_CREATED, K_PENDING_RECEIPTS,
    K_REWARDS_COUNT, K_REMINDER_SENT,
)
from utils.xp_boost import K_SURGE_UNTIL


class Response:
    def __init__(self, payload, status=200, headers=None):
        self.status = status
        self.payload = payload
        self.headers = headers or {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    async def json(self, **_):
        return self.payload


class VoteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = UserStore(str(Path(self.tmp.name) / "vote.db"))
        self.store.ensure_ready()
        self.now = xmas.EVENT_START_TS + 3600
        self.patchers = [
            patch.object(DB, "USER_STORE", self.store),
            patch.object(vote, "_now", lambda: self.now),
            patch.object(vote, "get_secret", return_value="Bearer fixture-token"),
            patch.object(xmas, "load_event_state", return_value={"override_phase": "active"}),
        ]
        for p in self.patchers:
            p.start()
        self.user = SimpleNamespace(send=AsyncMock())
        self.bot = SimpleNamespace(get_user=Mock(return_value=self.user), fetch_user=AsyncMock())
        self.cog = vote.VoteCog(self.bot)

    async def asyncTearDown(self):
        for p in reversed(self.patchers):
            p.stop()
        self.store.close()
        self.tmp.cleanup()

    def record(self, uid=55, age=30):
        ts = self.now - age
        return {"user_id": "1234567890", "platform_id": str(uid), "weight": 2,
                "created_at": vote._iso(ts), "expires_at": vote._iso(ts + 43200)}

    def http(self, *responses):
        self.cog._session = SimpleNamespace(closed=False, get=Mock(side_effect=responses))
        return self.cog._session.get

    def checkpoint(self):
        return json.loads(self.store.community_config_get(vote.SCAN_KEY))

    async def test_direct_vote_scanned_credited_and_dmed_without_command(self):
        record = self.record()
        req = self.http(Response({"cursor": "page2", "data": [record]}),
                        Response({"cursor": "end", "data": []}))
        await self.cog._scan_votes()
        p = await DB.get_user(55)
        self.assertEqual(p["coins"], 20000)
        self.assertEqual(p[K_SURGE_UNTIL], self.now + 10800)
        self.assertEqual(p["xmas_2026"]["presents"], 2)
        from utils.fallen_empire import passes
        self.assertEqual(passes(p), 2)
        self.assertEqual(p[K_PENDING_RECEIPTS], [])
        self.assertFalse(self.store.has("1234567890"))
        self.assertEqual(req.call_args_list[0].kwargs["headers"], {"Authorization": "Bearer fixture-token"})
        self.assertIn("startDate", req.call_args_list[0].kwargs["params"])
        self.assertEqual(req.call_args_list[1].kwargs["params"], {"cursor": "page2"})
        self.user.send.assert_awaited_once()
        self.assertIn("rewards delivered", self.user.send.call_args.kwargs["embed"].title)
        self.assertIn("+2 Azeroth Boss Battle Passes", self.user.send.call_args.kwargs["embed"].description)
        # Overlapping scan and restart replay exactly the same vote.
        self.cog = vote.VoteCog(self.bot)
        self.http(Response({"cursor": "same", "data": [record]}),
                  Response({"data": []}))
        await self.cog._scan_votes()
        self.assertEqual((await DB.get_user(55))["coins"], 20000)
        self.assertEqual(passes(await DB.get_user(55)), 2)
        self.user.send.assert_awaited_once()
        self.assertNotIn("cursor", self.checkpoint())

    async def test_pagination_restart_and_api_failure_does_not_skip(self):
        self.http(Response({"cursor": "next", "data": [self.record(55)]}),
                  Response({}, 503))
        with self.assertRaises(vote.VoteServiceError):
            await self.cog._scan_votes()
        self.assertEqual(self.checkpoint()["cursor"], "next")
        self.cog = vote.VoteCog(self.bot)
        req = self.http(Response({"cursor": "next2", "data": [self.record(56)]}),
                        Response({"data": []}))
        await self.cog._scan_votes()
        self.assertEqual(req.call_args_list[0].kwargs["params"], {"cursor": "next"})
        self.assertEqual((await DB.get_user(55))["coins"], 20000)
        self.assertEqual((await DB.get_user(56))["coins"], 20000)
        self.assertEqual(self.user.send.await_count, 2)

    async def test_new_vote_after_downtime_and_old_replay(self):
        first = self.record()
        self.http(Response({"cursor": "one", "data": [first]}), Response({"data": []}))
        await self.cog._scan_votes()
        # Two later votes accumulated during downtime, including an expired one.
        self.now += 25 * 3600
        second = self.record(age=13 * 3600)
        third = self.record(age=20)
        self.http(Response({"cursor": "three", "data": [second, third]}), Response({"data": []}))
        await self.cog._scan_votes()
        p = await DB.get_user(55)
        self.assertEqual(p["coins"], 60000)
        self.assertEqual(p[K_SURGE_UNTIL], self.now + 21600)
        self.assertEqual(p[K_REWARDS_COUNT], 3)
        replay = await DB.mutate_user(55, lambda p: vote._claim(
            p, self.now, second["created_at"], vote._parse_topgg_time(second["expires_at"])))
        self.assertFalse(replay["granted"])
        self.assertEqual((await DB.get_user(55))["coins"], 60000)

    async def test_legacy_migration_and_same_instant_format(self):
        record = self.record()
        created = record["created_at"]
        expires = vote._parse_topgg_time(record["expires_at"])
        profile = {"coins": 20000, K_LAST_CLAIM: self.now}
        self.assertFalse(vote._claim(profile, self.now, created, expires)["granted"])
        # Alternate ISO representations of an exact vote never pay twice.
        profile[K_LAST_VOTE_CREATED] = created.replace("Z", "+00:00")
        self.assertFalse(vote._claim(profile, self.now, created, expires)["granted"])
        self.assertEqual(profile["coins"], 20000)

    async def test_concurrent_duplicate_and_stale_profile_save(self):
        stale = await DB.get_user(55)
        raw = self.record()
        args = self.now, raw["created_at"], vote._parse_topgg_time(raw["expires_at"])
        results = await asyncio.gather(*(DB.mutate_user(55, lambda p: vote._claim(p, *args))
                                         for _ in range(5)))
        self.assertEqual(sum(r["granted"] for r in results), 1)
        # A pre-vote shop/battle snapshot can save its own changes without
        # undoing the background coins, XP Surge, boxes or duplicate ledger.
        stale["coins"] += 500
        await DB.update_user(55, stale)
        p = await DB.get_user(55)
        self.assertEqual(p["coins"], 20500)
        self.assertEqual(p["xmas_2026"]["presents"], 2)
        self.assertEqual(p[K_SURGE_UNTIL], self.now + 10800)
        self.assertEqual(p[K_REWARDS_COUNT], 1)
        await self.cog._deliver_receipt(55, raw["created_at"])
        await DB.update_user(55, stale)
        self.assertEqual((await DB.get_user(55))[K_PENDING_RECEIPTS], [])
        self.user.send.assert_awaited_once()

    async def test_dm_closed_or_transient_failure_never_blocks_reward(self):
        self.user.send.side_effect = RuntimeError("temporary outage")
        raw = self.record()
        self.http(Response({"cursor": "x", "data": [raw]}), Response({"data": []}))
        await self.cog._scan_votes()
        self.assertEqual((await DB.get_user(55))["coins"], 20000)
        self.assertEqual(len((await DB.get_user(55))[K_PENDING_RECEIPTS]), 1)
        self.user.send.side_effect = None
        await self.cog.reminder_worker.coro(self.cog)
        self.assertEqual((await DB.get_user(55))[K_PENDING_RECEIPTS], [])
        self.assertEqual(self.user.send.await_count, 2)
        # A Discord privacy refusal is terminal only for the notification.
        self.user.send.side_effect = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Closed DMs")
        raw = self.record(56)
        self.http(Response({"cursor": "y", "data": [raw]}), Response({"data": []}))
        await self.cog._scan_votes()
        self.assertEqual((await DB.get_user(56))["coins"], 20000)
        self.assertEqual((await DB.get_user(56))[K_PENDING_RECEIPTS], [])

    async def test_rate_limit_and_failed_winter_credit(self):
        self.http(Response({}, 429, {"Retry-After": "180"}))
        with self.assertRaises(vote.VoteServiceError):
            await self.cog._scan_votes()
        self.assertEqual(self.cog._retry_at, self.now + 180)
        req = self.http()
        await self.cog._scan_votes()
        req.assert_not_called()
        self.now += 181
        raw = self.record()
        self.http(Response({"cursor": "next", "data": [raw]}))
        with patch.object(xmas, "grant_presents", side_effect=RuntimeError("winter write failure")):
            with self.assertRaises(RuntimeError):
                await self.cog._scan_votes()
        self.assertFalse(self.store.has("55"))
        self.assertNotIn("cursor", self.checkpoint())
        self.http(Response({"cursor": "next", "data": [raw]}), Response({"data": []}))
        await self.cog._scan_votes()
        self.assertEqual((await DB.get_user(55))["coins"], 20000)

    async def test_invalid_platform_id_and_vote_command_no_manual_verify(self):
        invalid = self.record()
        invalid.pop("platform_id")
        self.http(Response({"cursor": "one", "data": [invalid]}), Response({"data": []}))
        await self.cog._scan_votes()
        self.assertFalse(self.store.has("1234567890"))
        interaction = SimpleNamespace(response=SimpleNamespace(send_message=AsyncMock()))
        await vote.VoteCog.vote.callback(self.cog, interaction)
        self.assertIn("automatically", interaction.response.send_message.call_args.kwargs["embed"].description)
        self.assertIn("No need", interaction.response.send_message.call_args.kwargs["embed"].description)

    async def test_closed_winter_event_grants_only_normal_reward(self):
        with patch.object(xmas, "load_event_state", return_value={"override_phase": "ended"}):
            raw = self.record()
            self.http(Response({"cursor": "one", "data": [raw]}), Response({"data": []}))
            await self.cog._scan_votes()
        p = await DB.get_user(55)
        self.assertEqual(p["coins"], 20000)
        self.assertNotIn("xmas_2026", p)
        self.assertNotIn("Winter Boxes", self.user.send.call_args.kwargs["embed"].description)


if __name__ == "__main__":
    unittest.main()
