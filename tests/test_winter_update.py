"""Unit tests for the Winter Stadium 2026 follow-up update."""
from __future__ import annotations

import importlib.util
import random
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from cogs.events import christmas_core as C

ROOT = Path(__file__).resolve().parents[1]


class TestWinterUpdate(unittest.TestCase):
    def test_daily_spawn_cap_200_vs_total_350(self):
        p: dict = {}
        t = C.EVENT_START_TS + 3600
        gained = 0
        for _ in range(15):
            gained += C.grant_spawn_snowflakes(p, 20, now=t)
        self.assertEqual(gained, 200)
        self.assertEqual(p["xmas_2026"]["daily_spawn_earned"], 200)
        self.assertEqual(p["xmas_2026"]["daily_earned"], 0)
        self.assertEqual(p["xmas_2026"]["daily_total_earned"], 200)

        # Battle/stamina grind still gets full 350, hitting 550 total daily cap
        battle_gain = C.grant_snowflakes(p, 400, capped=True, now=t)
        self.assertEqual(battle_gain, 350)
        self.assertEqual(p["xmas_2026"]["daily_earned"], 350)
        self.assertEqual(p["xmas_2026"]["daily_total_earned"], 550)

        # Next bonus source is blocked by the 550 hard cap
        self.assertEqual(C.grant_snowflakes(p, 100, capped=False, now=t), 0)

        # Next IST day resets all daily counters
        next_day = t + 24 * 3600
        self.assertEqual(C.grant_spawn_snowflakes(p, 20, now=next_day), 20)
        self.assertEqual(p["xmas_2026"]["daily_total_earned"], 20)

    def test_winter_box_shop_cost_is_80(self):
        self.assertEqual(C.SHOP_ITEMS["present"]["cost"], 80)
        self.assertEqual(C.SHOP_ITEMS["present"]["name"], "Winter Box")
        self.assertEqual(C.resolve_shop_key("winter_box"), "present")
        p: dict = {}
        C.grant_snowflakes(p, 100, capped=False, now=C.EVENT_START_TS + 10)
        res = C.buy_shop_item(p, "winter_box", now=C.EVENT_START_TS + 10, override="active")
        self.assertEqual(res["spent"], 80)
        self.assertEqual(p["xmas_2026"]["snowflakes"], 20)
        self.assertEqual(p["xmas_2026"]["presents"], 1)

    def test_tala_boss_spawns_every_102_spawns(self):
        state = {"guilds": {}}
        gs = C.get_guild_state(state, 123)
        for i in range(1, 102):
            cnt, fire = C.register_guild_spawn(gs)
            self.assertEqual(cnt, i)
            self.assertFalse(fire)
        cnt, fire = C.register_guild_spawn(gs)
        self.assertEqual(cnt, 102)
        self.assertTrue(fire)
        cnt, fire = C.register_guild_spawn(gs)
        self.assertEqual(cnt, 103)
        self.assertFalse(fire)
        for _ in range(100):
            _, fire = C.register_guild_spawn(gs)
            self.assertFalse(fire)
        cnt, fire = C.register_guild_spawn(gs)
        self.assertEqual(cnt, 204)
        self.assertTrue(fire)

    def test_winter_box_pity_100_guarantees_tala_set_piece_and_resets(self):
        p: dict = {}
        ev = C.ensure_event_profile(p)
        ev["presents"] = 1
        ev["winter_box_pity"] = 99

        # Force high roll so only pity can trigger the Tala Set drop
        class _HighRng:
            def random(self):
                return 0.99
            def randint(self, a, b):
                return a
            def choice(self, seq):
                return seq[0]

        res = C.open_presents(p, 1, rng=_HighRng())
        self.assertEqual(len(res["tala_pulls"]), 1)
        self.assertEqual(res["pity"], 0)
        self.assertEqual(p["xmas_2026"]["winter_box_pity"], 0)

        # Complete all 5 Tala Set items -> duplicate pays +150 SF
        for item in C.TALA_SET_ITEMS:
            C._grant_tala_item(p, item)
        ev["presents"] = 1
        ev["winter_box_pity"] = 99
        sf_before = ev["snowflakes"]
        res2 = C.open_presents(p, 1, rng=_HighRng())
        self.assertEqual(res2["tala_pulls"], [])
        self.assertEqual(ev["snowflakes"], sf_before + C.WINTER_DUP_SNOWFLAKES)

    def test_redeem_winter_coupon(self):
        p: dict = {}
        C.grant_winter_coupons(p, 1)
        res = C.redeem_winter_coupon(p, rng=random.Random(1))
        self.assertEqual(res["kind"], "tala_set")
        self.assertEqual(res["remaining_coupons"], 0)

        # Owning everything gives 1x Winter Box fallback
        for item in C.TALA_SET_ITEMS:
            C._grant_tala_item(p, item)
        for bey in C.WINTER_LIMITED_BEYS:
            p.setdefault("inventory", []).append(bey["name"])
        C.grant_winter_coupons(p, 1)
        boxes_before = p["xmas_2026"]["presents"]
        res2 = C.redeem_winter_coupon(p, rng=random.Random(1))
        self.assertEqual(res2["kind"], "winter_box")
        self.assertEqual(p["xmas_2026"]["presents"], boxes_before + 1)

    def test_tala_reward_includes_winter_champion_title(self):
        pkg = types.ModuleType("_tala_title_pkg")
        pkg.__path__ = [str(ROOT / "cogs" / "battle" / "boss")]
        sys.modules.setdefault("_tala_title_pkg", pkg)
        spec_ab = importlib.util.spec_from_file_location(
            "_tala_title_pkg.boss_abilities",
            ROOT / "cogs" / "battle" / "boss" / "boss_abilities.py",
        )
        mod_ab = importlib.util.module_from_spec(spec_ab)
        sys.modules["_tala_title_pkg.boss_abilities"] = mod_ab
        spec_ab.loader.exec_module(mod_ab)
        spec_tl = importlib.util.spec_from_file_location(
            "_tala_title_pkg.tala",
            ROOT / "cogs" / "battle" / "boss" / "tala.py",
        )
        tl = importlib.util.module_from_spec(spec_tl)
        sys.modules["_tala_title_pkg.tala"] = tl
        spec_tl.loader.exec_module(tl)
        self.assertEqual(tl.TALA["reward"]["title"], "Winter Champion")

    def test_tala_boss_total_hp_includes_bey_avatar_and_bit_beast(self):
        import json

        pkg = types.ModuleType("_tala_hp_pkg")
        pkg.__path__ = [str(ROOT / "cogs" / "battle" / "boss")]
        sys.modules.setdefault("_tala_hp_pkg", pkg)
        spec_ab = importlib.util.spec_from_file_location(
            "_tala_hp_pkg.boss_abilities",
            ROOT / "cogs" / "battle" / "boss" / "boss_abilities.py",
        )
        mod_ab = importlib.util.module_from_spec(spec_ab)
        sys.modules["_tala_hp_pkg.boss_abilities"] = mod_ab
        spec_ab.loader.exec_module(mod_ab)
        spec_tl = importlib.util.spec_from_file_location(
            "_tala_hp_pkg.tala",
            ROOT / "cogs" / "battle" / "boss" / "tala.py",
        )
        tl = importlib.util.module_from_spec(spec_tl)
        sys.modules["_tala_hp_pkg.tala"] = tl
        spec_tl.loader.exec_module(tl)

        bey = json.loads((ROOT / "beys" / "wolborg_silver.json").read_text(encoding="utf-8"))
        av = json.loads((ROOT / "avatars" / "tala.json").read_text(encoding="utf-8"))
        bb = json.loads((ROOT / "avatars" / "wolborg.json").read_text(encoding="utf-8"))

        expected_bey = int(bey["stats"]["hp"]) * 15
        expected_av = int(av["bonuses"]["hp_flat"]) * 15
        expected_bb = int(bb["bonuses"]["hp_flat"]) * 15
        expected_total = expected_bey + expected_av + expected_bb

        self.assertEqual(tl.TALA["hp"], expected_total)
        self.assertEqual(tl.TALA["hp_breakdown"]["bey_hp"], expected_bey)
        self.assertEqual(tl.TALA["hp_breakdown"]["avatar_hp"], expected_av)
        self.assertEqual(tl.TALA["hp_breakdown"]["bit_beast_hp"], expected_bb)
        self.assertEqual(tl.compute_tala_total_hp(), expected_total)

    def test_vote_grants_2_winter_boxes_only_when_event_open(self):
        # Stub discord/aiohttp minimally to import _claim without discord.py
        stub_keys = ("discord", "discord.app_commands", "discord.ext", "discord.ext.commands", "discord.ext.tasks", "aiohttp")
        saved = {k: sys.modules[k] for k in stub_keys if k in sys.modules}
        try:
            if "discord" not in sys.modules:
                class _FakeCog:
                    def __init_subclass__(cls, **kw):
                        pass

                fake_discord = types.ModuleType("discord")
                fake_app = types.ModuleType("discord.app_commands")
                fake_app.command = lambda **kw: (lambda fn: fn)
                fake_ext = types.ModuleType("discord.ext")
                fake_cmds = types.ModuleType("discord.ext.commands")
                fake_cmds.Cog = _FakeCog
                fake_cmds.Bot = object
                fake_tasks = types.ModuleType("discord.ext.tasks")
                fake_tasks.loop = lambda **kw: (lambda fn: type("_L", (), {"before_loop": lambda self, f: f, "start": lambda self: None, "cancel": lambda self: None})())
                fake_discord.app_commands = fake_app
                fake_discord.ext = fake_ext
                fake_discord.ui = types.SimpleNamespace(View=object, Button=object)
                fake_discord.ButtonStyle = types.SimpleNamespace(link=5)
                fake_discord.Embed = object
                fake_discord.Color = types.SimpleNamespace(orange=lambda: 0, blurple=lambda: 0, green=lambda: 0)
                sys.modules["discord"] = fake_discord
                sys.modules["discord.app_commands"] = fake_app
                sys.modules["discord.ext"] = fake_ext
                sys.modules["discord.ext.commands"] = fake_cmds
                sys.modules["discord.ext.tasks"] = fake_tasks
            if "aiohttp" not in sys.modules:
                fake_aio = types.ModuleType("aiohttp")
                fake_aio.ClientTimeout = lambda **kw: None
                fake_aio.ClientSession = object
                fake_aio.ContentTypeError = Exception
                fake_aio.ClientError = Exception
                sys.modules["aiohttp"] = fake_aio

            spec = importlib.util.spec_from_file_location("_vote_test_mod", ROOT / "cogs" / "vote.py")
            vote = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(vote)
        finally:
            for k in stub_keys:
                if k in saved:
                    sys.modules[k] = saved[k]
                else:
                    sys.modules.pop(k, None)

        self.assertEqual(vote.WINTER_BOX_REWARD, 2)
        self.assertIn("2 Winter Boxes", vote.VOTE_COMMAND_DESCRIPTION)
        self.assertIn("+2 Winter Boxes", vote.WINTER_BOX_REWARD_COPY)
        self.assertIn("during the Winter Event", vote.WINTER_BOX_REWARD_COPY)

        p_open: dict = {}
        with patch.object(C, "load_event_state", return_value={"override_phase": "active"}):
            res_open = vote._claim(p_open, C.EVENT_START_TS + 100, "2026-12-24T01:00:00Z", C.EVENT_START_TS + 43200)
        self.assertTrue(res_open["granted"])
        self.assertEqual(res_open["winter_boxes"], 2)
        self.assertEqual(p_open["xmas_2026"]["presents"], 2)

        p_closed: dict = {}
        with patch.object(C, "load_event_state", return_value={"override_phase": "ended"}):
            res_closed = vote._claim(p_closed, C.EVENT_GRACE_END_TS + 1000, "2027-01-01T01:00:00Z", C.EVENT_GRACE_END_TS + 43200)
        self.assertTrue(res_closed["granted"])
        self.assertEqual(res_closed["winter_boxes"], 0)
        self.assertNotIn("xmas_2026", p_closed)


if __name__ == "__main__":
    unittest.main()
