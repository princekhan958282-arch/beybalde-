"""Focused regression tests for Tala boss lookup and Winter Box reward fixes."""
from __future__ import annotations

import asyncio
import copy
import importlib.util
import json
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from cogs.events import christmas_core as C

ROOT = Path(__file__).resolve().parents[1]


class _SeqRng:
    """Deterministic RNG returning scripted floats/ints/choices."""

    def __init__(self, floats: list[float], ints: list[int] | None = None):
        self._floats = list(floats)
        self._ints = list(ints or [])

    def random(self) -> float:
        return self._floats.pop(0)

    def randint(self, a: int, b: int) -> int:
        if self._ints:
            return self._ints.pop(0)
        return a

    def choice(self, seq):
        return seq[0]


def _install_discord_stubs(monkeypatch):
    """Install minimal discord + database stubs so christmas.py loads without discord.py."""
    class _FakeCog:
        def __init_subclass__(cls, **kw):
            pass

        @classmethod
        def listener(cls, *args, **kwargs):
            return lambda fn: fn

    class _FakeView:
        def __init__(self, *, timeout=None):
            self.timeout = timeout
            self.children = []

    class _FakeButton:
        def __init__(self, **kw):
            self.label = kw.get("label")
            self.disabled = False
            self.style = kw.get("style")

    class _FakeEmbed:
        def __init__(self, title=None, description=None, color=None, colour=None):
            self.title = title
            self.description = description
            self.color = color if color is not None else colour
            self.fields = []
            self.footer = None
            self.image = None

        def add_field(self, **kw):
            self.fields.append(kw)

        def set_footer(self, **kw):
            self.footer = kw

        def set_image(self, **kw):
            self.image = kw

    def _decorator(*args, **kwargs):
        if args and callable(args[0]) and len(args) == 1 and not kwargs:
            return args[0]
        def wrap(fn):
            return fn
        return wrap

    class _FakeGroup:
        def __init__(self, fn):
            self.fn = fn

        def __call__(self, *args, **kwargs):
            return self.fn(*args, **kwargs)

        def command(self, *args, **kwargs):
            return _decorator

        def group(self, *args, **kwargs):
            return lambda f: _FakeGroup(f)

    fake_discord = types.ModuleType("discord")
    fake_discord.Embed = _FakeEmbed
    fake_discord.Interaction = object
    fake_discord.Member = object
    fake_discord.TextChannel = object
    fake_discord.Message = object
    fake_discord.SelectOption = lambda **kw: types.SimpleNamespace(**kw)
    fake_discord.ButtonStyle = types.SimpleNamespace(
        success=1, secondary=2, blurple=3, danger=4, primary=3
    )
    fake_discord.ui = types.SimpleNamespace(
        View=_FakeView,
        Button=_FakeButton,
        Select=object,
        button=lambda **kw: (lambda fn: fn),
    )
    fake_discord.abc = types.SimpleNamespace(Messageable=object)

    fake_app = types.ModuleType("discord.app_commands")
    fake_app.command = lambda **kw: (lambda fn: fn)
    fake_discord.app_commands = fake_app

    fake_cmds = types.ModuleType("discord.ext.commands")
    fake_cmds.Cog = _FakeCog
    fake_cmds.Bot = object
    fake_cmds.Context = object
    fake_cmds.command = lambda *a, **kw: (lambda fn: fn)
    fake_cmds.group = lambda *a, **kw: (lambda fn: _FakeGroup(fn))
    fake_cmds.guild_only = lambda: (lambda fn: fn)
    fake_cmds.has_permissions = lambda **kw: (lambda fn: fn)

    fake_ext = types.ModuleType("discord.ext")
    fake_ext.commands = fake_cmds
    fake_discord.ext = fake_ext

    monkeypatch.setitem(sys.modules, "discord", fake_discord)
    monkeypatch.setitem(sys.modules, "discord.app_commands", fake_app)
    monkeypatch.setitem(sys.modules, "discord.ext", fake_ext)
    monkeypatch.setitem(sys.modules, "discord.ext.commands", fake_cmds)

    # Stub panel_kit so christmas.py can import XmasSpec
    fake_panel = types.ModuleType("cogs.ui.panel_kit")
    fake_panel.PrefixSpec = object
    fake_panel.PanelAction = lambda *a, **kw: types.SimpleNamespace(args=a, kwargs=kw)
    fake_panel.PanelView = object
    fake_ui = types.ModuleType("cogs.ui")
    fake_ui.panel_kit = fake_panel
    monkeypatch.setitem(sys.modules, "cogs.ui", fake_ui)
    monkeypatch.setitem(sys.modules, "cogs.ui.panel_kit", fake_panel)

    # Stub utils.database backed by an in-memory atomic store
    store: dict[str, dict] = {}

    async def fake_get_user(uid):
        return copy.deepcopy(store.get(str(uid), {"coins": 0}))

    async def fake_mutate_user(uid, fn, touch=True):
        key = str(uid)
        working = copy.deepcopy(store.get(key, {"coins": 0}))
        result = fn(working)
        store[key] = working  # only commits if fn does not raise
        return result

    fake_db = types.ModuleType("utils.database")
    fake_db.get_announce_channel = lambda gid: None
    fake_db.get_spawn_channel = lambda gid: None
    fake_db.get_user = fake_get_user
    fake_db.load_users = lambda: copy.deepcopy(store)
    fake_db.mutate_user = fake_mutate_user
    monkeypatch.setitem(sys.modules, "utils.database", fake_db)

    spec = importlib.util.spec_from_file_location(
        "_test_christmas_mod", ROOT / "cogs" / "events" / "christmas.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod, store


def _make_interaction(user_id=101, channel_id=555):
    resp = types.SimpleNamespace(send_message=AsyncMock())
    return types.SimpleNamespace(
        user=types.SimpleNamespace(id=user_id, mention=f"<@{user_id}>", display_name="Tester"),
        channel_id=channel_id,
        response=resp,
    )


# ── 1. Tala Boss Cog Lookup & Launch ──────────────────────────────────────────

@pytest.mark.parametrize("registered_name", ["Boss", "Bosses", "BossBattle"])
def test_tala_boss_button_finds_registered_cog_and_launches(monkeypatch, registered_name):
    xmas, _store = _install_discord_stubs(monkeypatch)
    fake_tala = types.ModuleType("cogs.battle.boss.tala")
    fake_tala.TALA_IMAGE_URL = "https://example.com/tala.png"
    boss_pkg = types.ModuleType("cogs.battle.boss")
    boss_pkg.tala = fake_tala
    monkeypatch.setitem(sys.modules, "cogs.battle.boss", boss_pkg)
    monkeypatch.setitem(sys.modules, "cogs.battle.boss.tala", fake_tala)

    boss_cog = types.SimpleNamespace(launch=AsyncMock())
    bot = types.SimpleNamespace(get_cog=lambda name: boss_cog if name == registered_name else None)
    cog = xmas.ChristmasCog(bot)

    sent = {}

    async def fake_send(*args, **kwargs):
        sent.update(kwargs)

    channel = types.SimpleNamespace(send=fake_send)
    asyncio.run(cog._post_tala_boss_challenge(channel))

    view = sent["view"]
    interaction = _make_interaction()
    asyncio.run(view.btn_challenge(interaction, None))

    boss_cog.launch.assert_awaited_once_with(interaction, "tala")
    interaction.response.send_message.assert_not_awaited()


def test_tala_boss_button_handles_missing_cog_gracefully(monkeypatch):
    xmas, _store = _install_discord_stubs(monkeypatch)
    fake_tala = types.ModuleType("cogs.battle.boss.tala")
    fake_tala.TALA_IMAGE_URL = "https://example.com/tala.png"
    boss_pkg = types.ModuleType("cogs.battle.boss")
    boss_pkg.tala = fake_tala
    monkeypatch.setitem(sys.modules, "cogs.battle.boss", boss_pkg)
    monkeypatch.setitem(sys.modules, "cogs.battle.boss.tala", fake_tala)

    bot = types.SimpleNamespace(get_cog=lambda _name: None)
    cog = xmas.ChristmasCog(bot)
    sent = {}

    async def fake_send(*args, **kwargs):
        sent.update(kwargs)

    asyncio.run(cog._post_tala_boss_challenge(types.SimpleNamespace(send=fake_send)))
    view = sent["view"]
    interaction = _make_interaction()
    asyncio.run(view.btn_challenge(interaction, None))

    interaction.response.send_message.assert_awaited_once()
    msg = interaction.response.send_message.await_args.args[0]
    assert "unavailable" in msg.lower()


def test_boss_cog_source_registers_as_boss():
    text = (ROOT / "cogs" / "battle" / "boss" / "boss_battle.py").read_text(encoding="utf-8")
    assert 'class BossCog(commands.Cog, name="Boss"):' in text


# ── 2. Every Winter Box Reward Category (Deterministic) ───────────────────────

def test_all_winter_box_reward_categories_and_persistence():
    now = C.EVENT_START_TS + 3600
    p: dict = {"coins": 1_000}
    C.grant_presents(p, 6, now=now)

    # 1 box per category:
    # roll < 0.01 -> Tala Set
    res_tala = C.open_presents(p, 1, rng=_SeqRng([0.005]), now=now)
    assert len(res_tala["tala_pulls"]) == 1
    assert p["xmas_2026"]["winter_box_pity"] == 0

    # 0.01 <= roll < 0.04 -> Winter Limited Bey
    res_wb = C.open_presents(p, 1, rng=_SeqRng([0.02]), now=now)
    assert len(res_wb["winter_bey_pulls"]) == 1
    assert res_wb["winter_bey_pulls"][0]["name"] in p["inventory"]

    # 0.04 <= roll < 0.14 -> Avatar Pack (r.random() < 0.5)
    res_av = C.open_presents(p, 1, rng=_SeqRng([0.08, 0.2]), now=now)
    assert len(res_av["avatar_packs"]) == 1
    assert res_av["avatar_packs"][0] in ("common", "rare")

    # 0.04 <= roll < 0.14 -> Booster Pack (r.random() >= 0.5)
    res_bp = C.open_presents(p, 1, rng=_SeqRng([0.08, 0.8]), now=now)
    assert res_bp["booster_packs"] == 1

    # 0.14 <= roll < 0.40 -> EXP Surge
    res_xp = C.open_presents(p, 1, rng=_SeqRng([0.25]), now=now)
    assert res_xp["surge_minutes"] in (15, 30)
    assert p["xp_surge_until"] == int(now + res_xp["surge_minutes"] * 60)

    # 0.40 <= roll < 0.70 -> Snowflakes
    sf_before = p["xmas_2026"]["snowflakes"]
    res_sf = C.open_presents(p, 1, rng=_SeqRng([0.55], ints=[77]), now=now)
    assert res_sf["snowflakes"] == 77
    assert p["xmas_2026"]["snowflakes"] == sf_before + 77

    # Give 1 more box for Beycoins (0.70 <= roll)
    C.grant_presents(p, 1, now=now)
    coins_before = p["coins"]
    res_c = C.open_presents(p, 1, rng=_SeqRng([0.90], ints=[4_500]), now=now)
    assert res_c["coins"] == 4_500
    assert p["coins"] == coins_before + 4_500


def test_exp_surge_extends_active_timer():
    now = C.EVENT_START_TS + 100
    p: dict = {}
    end1 = C.extend_xp_surge(p, 30, now=now)
    assert end1 == int(now + 30 * 60)
    end2 = C.extend_xp_surge(p, 15, now=now + 60)
    assert end2 == int(end1 + 15 * 60)


# ── 3. Tala Set Avatar Canonical Ownership & Legacy Compatibility ─────────────

def test_tala_avatar_uses_canonical_inventory_and_blocks_duplicates():
    tala_av = next(it for it in C.TALA_SET_ITEMS if it["id"] == "avatar_og_tala")
    bb_av = next(it for it in C.TALA_SET_ITEMS if it["id"] == "avatar_bb_wolborg")

    p: dict = {}
    granted, queued = C._grant_tala_item(p, tala_av)
    assert (granted, queued) == (True, False)
    assert "avatar_og_tala" in p["avatar_inventory"]
    assert "avatar_og_tala" in p["avatar"]["cards"]
    assert C._owns_tala_item(p, tala_av) is True
    assert C._grant_tala_item(p, tala_av) == (False, False)

    # Legacy owned_avatars profile is still recognized as owned
    legacy_prof = {"owned_avatars": ["avatar_bb_wolborg"]}
    assert C._owns_tala_item(legacy_prof, bb_av) is True

    # Pending entry inside avatar_rewards dict is recognized as owned
    pending_prof = {
        "avatar_rewards": {
            "xmas:1": {"id": "xmas:1", "avatar_id": "avatar_bb_wolborg", "state": "pending"}
        }
    }
    assert C._owns_tala_item(pending_prof, bb_av) is True

    # Resolved 'sell' entry is NOT treated as owned
    sold_prof = {
        "avatar_rewards": {
            "xmas:1": {"id": "xmas:1", "avatar_id": "avatar_bb_wolborg", "state": "sell"}
        }
    }
    assert C._owns_tala_item(sold_prof, bb_av) is False


# ── 4. Avatar Pack Grant Bugfix (module-level avatar_is_available) ────────────

def test_grant_avatar_pack_sync_uses_module_level_availability_and_enqueues(monkeypatch):
    xmas, _store = _install_discord_stubs(monkeypatch)

    sample_av = {"id": "av_frost", "name": "Frost", "rarity": "Rare"}

    fake_avatar_pkg = types.ModuleType("cogs.avatar")
    fake_engine_instance = types.SimpleNamespace(get_all_avatars=lambda: [sample_av])
    fake_avatar_pkg.avatar_engine = fake_engine_instance

    fake_engine_mod = types.ModuleType("cogs.avatar.avatar_engine")
    fake_engine_mod.avatar_is_available = lambda av, now=None: True

    enqueued = []

    def fake_enqueue(profile, aid, *, reward_id=None, channel_id=None, **kw):
        row = {"id": reward_id, "avatar_id": aid, "name": "Frost", "state": "pending", "channel_id": channel_id}
        profile.setdefault("avatar_rewards", {})[reward_id] = row
        enqueued.append(row)
        return dict(row)

    fake_rewards_mod = types.ModuleType("cogs.avatar.avatar_rewards")
    fake_rewards_mod.enqueue = fake_enqueue

    fake_shop_mod = types.ModuleType("cogs.avatar.avatar_shop")
    fake_shop_mod.PACK_GUARANTEE = {"rare": "Rare"}
    fake_shop_mod.PACK_POOL = {"rare": ["Common", "Rare"]}
    fake_shop_mod._pull_from_pool = lambda *a, **kw: sample_av

    monkeypatch.setitem(sys.modules, "cogs.avatar", fake_avatar_pkg)
    monkeypatch.setitem(sys.modules, "cogs.avatar.avatar_engine", fake_engine_mod)
    monkeypatch.setitem(sys.modules, "cogs.avatar.avatar_rewards", fake_rewards_mod)
    monkeypatch.setitem(sys.modules, "cogs.avatar.avatar_shop", fake_shop_mod)

    profile: dict = {"coins": 0}
    note, reward = xmas._grant_avatar_pack_sync(profile, "rare", channel_id=999, tag="xmas_box", seq=1)

    assert "fallback" not in note.lower()
    assert reward is not None
    assert reward["avatar_id"] == "av_frost"
    assert reward["id"] in profile["avatar_rewards"]
    assert profile["coins"] == 0
    assert len(enqueued) == 1


# ── 5. xmas_open Atomicity, Retry Safety & Immediate Avatar Presentation ──────

def test_xmas_open_atomic_rollback_and_immediate_present(monkeypatch):
    xmas, store = _install_discord_stubs(monkeypatch)
    user_id = 777
    store[str(user_id)] = {"coins": 0, "xmas_2026": {"presents": 2, "snowflakes": 0}}

    # Failure inside pack grant rolls back box deduction
    def boom(*a, **kw):
        raise RuntimeError("boom")

    monkeypatch.setattr(xmas, "_grant_booster_pack_sync", boom)
    monkeypatch.setattr(C, "open_presents", lambda prof, n: (
        C.ensure_event_profile(prof).__setitem__("presents", prof["xmas_2026"]["presents"] - n)
        or {
            "opened": n, "avatar_packs": [], "booster_packs": 1, "lines": ["booster"],
            "remaining_presents": prof["xmas_2026"]["presents"], "pity": 1, "pity_max": 100,
            "tala_pulls": [], "winter_bey_pulls": [],
        }
    ))
    cog = xmas.ChristmasCog(types.SimpleNamespace(get_cog=lambda _: None))
    ctx = types.SimpleNamespace(
        author=types.SimpleNamespace(id=user_id),
        channel=types.SimpleNamespace(id=123),
        send=AsyncMock(),
    )
    with pytest.raises(RuntimeError, match="boom"):
        asyncio.run(cog.xmas_open(ctx, 1))
    assert store[str(user_id)]["xmas_2026"]["presents"] == 2  # NOT lost!

    # Success path with avatar pack presents immediately after commit
    presented = []

    async def fake_present(bot, uid, reward, ch):
        presented.append((uid, reward["id"]))

    fake_rewards_mod = types.ModuleType("cogs.avatar.avatar_rewards")
    fake_rewards_mod.present = fake_present
    monkeypatch.setitem(sys.modules, "cogs.avatar.avatar_rewards", fake_rewards_mod)

    monkeypatch.setattr(C, "open_presents", lambda prof, n: (
        C.ensure_event_profile(prof).__setitem__("presents", prof["xmas_2026"]["presents"] - n)
        or {
            "opened": n, "avatar_packs": ["rare"], "booster_packs": 0, "lines": ["avatar pack"],
            "remaining_presents": prof["xmas_2026"]["presents"], "pity": 1, "pity_max": 100,
            "tala_pulls": [], "winter_bey_pulls": [],
        }
    ))
    monkeypatch.setattr(
        xmas,
        "_grant_avatar_pack_sync",
        lambda prof, tier, **kw: ("queued", {"id": "rw:1", "avatar_id": "av_frost"}),
    )

    asyncio.run(cog.xmas_open(ctx, 1))
    assert store[str(user_id)]["xmas_2026"]["presents"] == 1
    assert presented == [(user_id, "rw:1")]
    ctx.send.assert_awaited_once()


# ── 6. Winter Limited Beys Duplicate Handling & Spawn Pool Exclusion ──────────

def test_winter_limited_beys_excluded_from_normal_spawn_and_deduped():
    for filename in ("soar_phoenix.json", "beat_tyranno.json", "wolborg_silver.json"):
        data = json.loads((ROOT / "beys" / filename).read_text(encoding="utf-8"))
        assert data["can_spawn"] is False
        assert data["spawn_enabled"] is False
        assert data["booster_exclusive"] is False
        assert data["winter_exclusive"] is True

    now = C.EVENT_START_TS + 100
    p: dict = {"inventory": ["Soar Phoenix"]}
    C.grant_presents(p, 1, now=now)
    res = C.open_presents(p, 1, rng=_SeqRng([0.02]), now=now)
    assert res["winter_bey_pulls"] == []
    assert res["snowflakes"] == C.WINTER_DUP_SNOWFLAKES
    assert p["xmas_2026"]["snowflakes"] == C.WINTER_DUP_SNOWFLAKES


# ── 7. Daily Snowflake Caps (350 Grind + 200 Spawn, 550 Hard Total Cap) ──────

def test_snowflake_separate_caps_hard_550_and_secret_santa_exemption():
    now = C.EVENT_START_TS + 3600
    p: dict = {}

    # 350 grind + 200 spawn are separate caps totaling 550/day
    assert C.grant_snowflakes(p, 400, capped=True, now=now) == 350
    assert C.grant_spawn_snowflakes(p, 250, now=now) == 200
    assert p["xmas_2026"]["daily_earned"] == 350
    assert p["xmas_2026"]["daily_spawn_earned"] == 200
    assert p["xmas_2026"]["daily_total_earned"] == 550
    assert p["xmas_2026"]["snowflakes"] == 550

    # Bonus sources (Advent/Boxes/Drops/Boss/Codes) are hard-capped at 550
    assert C.grant_snowflakes(p, 150, capped=False, now=now) == 0
    advent_res = C.claim_advent(p, now=now)
    assert advent_res["base_snowflakes"] == 0
    assert p["xmas_2026"]["snowflakes"] == 550

    # Secret Santa player-to-player gift passes respect_total_cap=False
    assert C.grant_snowflakes(p, 100, capped=False, respect_total_cap=False, now=now) == 100
    assert p["xmas_2026"]["snowflakes"] == 650

    # Legacy profile without daily_total_earned does not double-count old daily_earned
    legacy = {
        "xmas_2026": {
            "daily_date": C.ist_date_str(now),
            "daily_earned": 200,
            "daily_spawn_earned": 120,
            "snowflakes": 200,
            "total_earned": 200,
        }
    }
    ev = C.ensure_event_profile(legacy, now=now)
    assert ev["daily_total_earned"] == 200

