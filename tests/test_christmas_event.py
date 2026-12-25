"""Unit & visual smoke tests for Beycord's Winter Stadium 2026 Christmas Event."""
from __future__ import annotations

import io
import random
from datetime import datetime

import pytest

from cogs.events import christmas_core as C
from utils import info_card_cosmetics as IC
from utils import profile_cosmetics as PC


def _ts(y, m, d, hh=0, mm=0, ss=0) -> float:
    return datetime(y, m, d, hh, mm, ss, tzinfo=C.IST).timestamp()


def test_event_phases_ist():
    assert C.current_phase(_ts(2026, 12, 23, 23, 59, 59)) == "before"
    assert C.current_phase(_ts(2026, 12, 24, 0, 0, 0)) == "active"
    assert C.current_phase(_ts(2026, 12, 29, 0, 0, 0)) == "active"
    assert C.current_phase(_ts(2027, 1, 22, 23, 59, 59)) == "active"
    assert C.current_phase(_ts(2027, 1, 22, 23, 59, 59) + .5) == "active"
    assert C.current_phase(_ts(2027, 1, 23, 0, 0, 0)) == "grace"
    assert C.current_phase(_ts(2027, 1, 24, 23, 59, 59)) == "grace"
    assert C.current_phase(_ts(2027, 1, 25, 0, 0, 0)) == "ended"
    assert C.current_phase(_ts(2026, 12, 20), override="active") == "active"
    assert C.EVENT_END_TS + 1 - C.EVENT_START_TS == 30 * 86400
    assert C.EVENT_GRACE_END_TS - C.EVENT_END_TS == 2 * 86400
    assert C.is_earning_open(_ts(2027, 1, 22, 12))
    assert not C.is_earning_open(_ts(2027, 1, 23, 12))
    assert C.is_shop_open(_ts(2027, 1, 23, 12))
    assert not C.is_shop_open(_ts(2027, 1, 25, 0, 0, 1))
    assert "Jan 22, 2027" in C.EVENT_WINDOW_LABEL
    assert "Jan 24, 2027" in C.EVENT_SCHEDULE_FOOTER
    assert C.EVENT_WINDOW_LABEL in C.XMAS2026_ANNOUNCEMENT["description"]


def test_daily_grind_cap_and_rollover():
    p = {}
    day1 = _ts(2026, 12, 24, 12)
    day2 = _ts(2026, 12, 25, 0, 5)

    assert C.grant_snowflakes(p, 200, capped=True, now=day1) == 200
    assert C.grant_snowflakes(p, 200, capped=True, now=day1) == 150  # hits 350 grind cap
    assert C.grant_snowflakes(p, 50, capped=True, now=day1) == 0
    # Bonus sources bypass the 350 grind cap but stop at the 550 hard total cap
    assert C.grant_snowflakes(p, 100, capped=False, now=day1) == 100
    assert C.grant_snowflakes(p, 200, capped=False, now=day1) == 100  # hits 550 total cap
    assert C.grant_snowflakes(p, 50, capped=False, now=day1) == 0
    assert p[C.EVENT_ID]["snowflakes"] == 550
    assert p[C.EVENT_ID]["total_earned"] == 550
    assert p[C.EVENT_ID]["daily_total_earned"] == 550

    # Rollover at 00:00 IST resets all daily counters
    assert C.grant_snowflakes(p, 80, capped=True, now=day2) == 80
    assert p[C.EVENT_ID]["daily_earned"] == 80
    assert p[C.EVENT_ID]["daily_total_earned"] == 80


def test_advent_calendar_progression_and_finale_theme():
    p = {"coins": 0}
    for idx in range(5):
        now = _ts(2026, 12, 24 + idx, 10)
        res = C.claim_advent(p, now=now)
        assert res["day"] == idx + 1
        # Same-day double claim is blocked
        with pytest.raises(C.EventError):
            C.claim_advent(p, now=now + 3600)
        if idx == 4:
            assert res["info_theme"] == C.EVENT_THEME_INFO
            assert C.EVENT_THEME_INFO in IC.owned_info_themes(p)
            assert IC.equipped_info_theme(p) == C.EVENT_THEME_INFO

    # Cannot claim past day 5
    with pytest.raises(C.EventError):
        C.claim_advent(p, now=_ts(2026, 12, 28, 22))


def test_advent_day5_already_owned_theme_gives_bonus_snowflakes():
    p = {}
    IC.grant_info_card_theme(p, C.EVENT_THEME_INFO, equip=True)
    for idx in range(5):
        res = C.claim_advent(p, now=_ts(2026, 12, 24 + idx, 10))
    assert res["already_owned_theme"] is True
    assert res["dup_theme_snowflakes"] == 300


def test_present_boxes_loot_and_validation():
    p = {"coins": 0}
    C.grant_presents(p, 10)
    rng = random.Random(42)
    res = C.open_presents(p, 5, rng=rng, now=_ts(2026, 12, 25, 12))
    assert res["opened"] == 5
    assert res["remaining_presents"] == 5
    assert len(res["lines"]) == 5
    assert "casino_coins" not in p
    assert p[C.EVENT_ID]["snowflakes"] >= 0

    with pytest.raises(C.EventError):
        C.open_presents(p, 11)
    with pytest.raises(C.EventError):
        C.open_presents(p, 6)


def test_event_shop_and_exclusive_cosmetics_blocked_from_coin_shop():
    p = {"coins": 999_999}
    with pytest.raises(PC.ProfileCosmeticError):
        PC.apply_profile_purchase(p, C.EVENT_THEME_PROFILE)
    with pytest.raises(IC.InfoCardCosmeticError):
        IC.apply_info_card_purchase(p, C.EVENT_THEME_INFO)

    day = _ts(2027, 1, 23, 12)  # grace period: shop still open!
    C.grant_snowflakes(p, 500, capped=False, now=day - 86400)
    C.grant_snowflakes(p, 500, capped=False, now=day)
    res = C.buy_shop_item(p, "profile", now=day)
    assert res["key"] == "profile_theme"
    assert C.EVENT_THEME_PROFILE in PC.owned_themes(p)
    assert PC.equipped_theme(p) == C.EVENT_THEME_PROFILE
    assert p[C.EVENT_ID]["snowflakes"] == 350

    # Duplicate permanent purchase blocked
    with pytest.raises(C.EventError):
        C.buy_shop_item(p, "profile_theme", now=day)

    # Closed after grace period
    with pytest.raises(C.EventError):
        C.buy_shop_item(p, "present", now=_ts(2027, 1, 25, 1))


def test_secret_santa_validation():
    now = _ts(2026, 12, 25, 15)
    p = {}
    C.grant_snowflakes(p, 400, capped=False, now=now)
    C.grant_presents(p, 4, now=now)

    # Self-gift blocked
    with pytest.raises(C.EventError):
        C.validate_gift(p, 1, 1, "present", 1, sender_created_at_ts=now - 864000, now=now)
    # New account (<24h) blocked
    with pytest.raises(C.EventError):
        C.validate_gift(p, 1, 2, "present", 1, sender_created_at_ts=now - 3600, now=now)
    # Valid gift
    norm, amt = C.validate_gift(p, 1, 2, "box", 2, sender_created_at_ts=now - 864000, now=now)
    assert (norm, amt) == ("present", 2)
    # Daily cap hit
    p[C.EVENT_ID]["gifts_sent_count"] = C.GIFT_DAILY_LIMIT
    with pytest.raises(C.EventError):
        C.validate_gift(p, 1, 2, "snowflakes", 10, sender_created_at_ts=now - 864000, now=now)


def test_frost_dragoon_raid_lifecycle_and_payouts():
    now = _ts(2026, 12, 25, 12)
    boss = C.create_boss_doc(123, active_player_count=4, hp_override=1_000, now=now)
    assert C.is_boss_live(boss, now=now)

    hit1 = C.apply_boss_hit(boss, 101, 100, now=now, rng=random.Random(1))
    assert hit1["dealt"] > 0
    # 30s cooldown enforced
    with pytest.raises(C.EventError):
        C.apply_boss_hit(boss, 101, 100, now=now + 10)
    # Second player finishes boss
    hit2 = C.apply_boss_hit(boss, 102, 200, now=now + 5, rng=random.Random(2))
    assert hit2["killed"] is True
    assert boss["hp"] == 0
    assert not C.is_boss_live(boss, now=now + 5)

    payouts = C.compute_boss_payouts(boss)
    assert len(payouts) == 2
    assert payouts[0]["presents"] == 2
    assert payouts[1]["presents"] == 1
    assert any(p["killer"] for p in payouts)


def test_winter_state_atomic_persistence(tmp_path):
    target = str(tmp_path / "christmas_2026.json")
    data = C.load_event_state(target)
    gs = C.get_guild_state(data, 999)
    gs["last_drop_ts"] = 12345.0
    C.save_event_state(data, target)
    reloaded = C.load_event_state(target)
    assert reloaded["guilds"]["999"]["last_drop_ts"] == 12345.0


def test_winter_cards_render_cleanly():
    pil = pytest.importorskip("PIL.Image")
    from utils import info_card_winter, winter_theme

    blade = {
        "name": "Astral Valkyrie",
        "rarity": "Ultimate",
        "type": "Attack",
        "spin": "Right",
        "level": 50,
        "description": "A soaring starlit blade forged for the Winter Stadium.",
        "stats": {"attack": 135, "defense": 82, "stamina": 74, "special": 120, "hp": 165},
        "special_move": {"name": "Frost Skyrend", "description": "Strikes with icy precision for massive bonus damage."},
        "abilities": [
            {"name": "Glacier Edge", "description": "Boosts Attack by 15% on winning clashes."},
            {"name": "Starlight Recovery", "description": "Restores 80 HP once per battle below 40% HP."},
        ],
    }
    profile = {
        "wins": 42,
        "losses": 11,
        "coins": 128_500,
        "rank_score": 1_850,
        "xp": 14_200,
        "win_streak": 6,
        "best_streak": 12,
        "inventory": ["Astral Valkyrie", "Dranzer", "Cosmic Pegasus"],
        C.EVENT_ID: {"snowflakes": 740},
    }
    player = {"name": "Prince", "id": 123456, "guild_name": "FrostBladers"}

    prof_img = winter_theme.render_winter_profile_card(player, profile, blade, total_beys=101, rank_position=4)
    assert prof_img.size == winter_theme.WINTER_PROFILE_SIZE

    buf = info_card_winter.render(blade, parts={"disk": "Giga", "driver": "Xtreme'"})
    assert buf is not None
    parsed = pil.open(io.BytesIO(buf.getvalue()))
    assert parsed.size == info_card_winter.INFO_SIZE


def test_redeem_parses_snowflakes_and_presents():
    pytest.importorskip("discord")
    from cogs.codes import redeem
    rewards, err = redeem.parse_rewards("snowflakes:150,presents:2,coins:5000")
    assert err is None
    assert len(rewards) == 3
    text = redeem.describe(rewards)
    assert "Snowflakes" in text
    assert "Mystery Present Box" in text
